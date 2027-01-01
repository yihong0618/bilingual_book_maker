"""The run's extra endpoints: the image model and the classify model.

A run has one endpoint of its own (`--api_base`, `--model`, `--key`, or a
`--provider` entry). Two kinds of step may want another one (owner, 260923):

- the steps that look at a page image (today the PDF route's region-role
  pass) want a vision model, named by `--img-model` / `--img-base-url` /
  `--img-key` or the provider entry's `img_*` fields;
- every classification step (plan mode's unit classifier; the PDF route has
  no classification step yet) wants a classifier -- a JSON-schema-capable
  model, or a Jev-compatible one -- named by
  `--classify-model` / `--classify-base-url` / `--classify-key` or the entry's
  `classify_*` fields.

Resolution, one chain each:

    image     --img-model  ->  provider img_model       ->  off
    classify  --classify-model  ->  provider classify_model  ->  the run's own

The image chain never falls back to the run's model (owner ruling 260923
22:30): a vision step runs only when a model was designated for it, so no
default needs a model that can read images. `--img-model none` turns a
provider entry's image model off for one run.

A choice with no address of its own is the run's endpoint with another
model: the same format, base and key. A choice with its own address speaks
the format that address resolves to (`infer_api_format`); anything but the
OpenAI shape is refused before anything is paid for, because the image and
schema channels exist only there. A key is bound to an address (lead ruling
260923, Codex review): `--img-key` / `--classify-key`; else the run's key
when the choice calls the run's effective address (after any `--api_base`);
else the entry's key variable when the choice calls the address that entry
names; else what that address's format reads from the environment.

`jev` (TypeSafe's System One classifier) is a classify endpoint of its own
kind, and so is any server that speaks its wire format (packet J, 260924:
a gateway in front of TypeSafe -- Vercel's, or Cloudflare AI Gateway with
TypeSafe as a custom provider -- or a server at a `/systemone` address).
The same three flags reach them all; `is_jev_wire` says which (model, base)
pairs speak it, and with no base the official endpoint is called. Key
variables are read implicitly only at typesafe.ai (`JEV_API_KEY` /
`TYPESAFE_API_KEY`); at any other address (a gateway) the key is passed
explicitly. A Cloudflare gateway's own token (`CF_AIG_TOKEN`) is read and
sent only to gateway.ai.cloudflare.com.

Resolution precedes client construction; keyless callers never bind a credential.
"""

from dataclasses import dataclass, replace
from os import environ as env
from urllib.parse import urlparse

from rich.markup import escape

from book_maker.provider_loader import endpoint_notice, resolve_provider
from book_maker.redaction import public_address
from book_maker.translator import (
    FORMAT_DEFAULT_BASES,
    FORMAT_DICT,
    LLM_FORMATS,
    ROUTE_DICT,
)
from book_maker.translator.base_translator import PriceTable
from book_maker.translator.orcarouter_translator import ORCAROUTER_API_BASE

SOURCE_CLI = "cli"
SOURCE_PROVIDER = "provider"
SOURCE_RUN = "run"
SOURCE_OFF = "off"

# The lead's text, verbatim (packet F, 260923): the six flags' help.
HELP_IMG_MODEL = "Vision model for the steps that look at a page image (today: correcting the layout detector's region roles on the PDF route). Resolution: this flag, else the provider entry's img_model, else off; 'none' turns a provider entry's image model off. The run's own model is never used for images unless named here."
HELP_IMG_BASE_URL = "Endpoint for --img-model when it is not the run's endpoint (OpenAI-compatible only)."
HELP_IMG_KEY = "API key for --img-base-url. Default: the run's key when the endpoint is the run's own; else the provider entry's img_env_key when the endpoint is the entry's own; else the variable of the vendor whose own address is called, such as OPENAI_API_KEY at OpenAI. A key is never sent to an address it was not given for."
HELP_CLASSIFY_MODEL = "Model for every classification step: plan mode's unit classifier (the PDF route has no classification step yet). Resolution: this flag, else the provider entry's classify_model, else the run's own model. --plan-classify-model is the old name of this flag. Asked over a JSON schema where its endpoint verifies one, else over a plain conversation. 'jev' asks TypeSafe's Jev classifier (default host api.typesafe.ai, key JEV_API_KEY); a Jev-compatible server (a gateway, or an address ending in /systemone) is reached by its URL in --classify-base-url."
HELP_CLASSIFY_BASE_URL = "Base URL for --classify-model: an OpenAI-compatible endpoint, or a Jev-compatible classifier's URL (a path ending in /systemone is used as is)."
HELP_CLASSIFY_KEY = "API key for --classify-base-url; same default rule as --img-key. JEV_API_KEY or TYPESAFE_API_KEY is read only at a typesafe.ai address; a Cloudflare AI Gateway's token, CF_AIG_TOKEN, only at gateway.ai.cloudflare.com."
# The lead's text, verbatim (packet H item 14, owner ruling 260924).
HELP_CLASSIFY_MIN_CONFIDENCE = "Confidence gate for a Jev-compatible classifier, 0 to 1: a 'skip' whose probability is below it becomes 'translate'; 'translate' is never gated. Default 0.95, measured 260924 on the epub3-samples corpus against gpt-5.6-luna with a lost skip costing ten extra translates. On two options the probability is never below 0.5, so a lower value turns the gate off. BBM_JEV_MIN_CONFIDENCE sets it for a run without the flag."

# The run's closing usage line for a classifier on an endpoint of its own
# (packet F: "Classifier ({model} at {base}): ..."); the image model's is
# `pipeline.messages.IMAGE_MODEL_USAGE`.
CLASSIFIER_USAGE = "Classifier ({model} at {base}): {summary}"

# The lead's text, verbatim (packet F, 260923).
IMG_ENDPOINT_UNSUPPORTED = (
    "--img-model needs an OpenAI-compatible endpoint; {base} resolves to the "
    "{api_format} format."
)
CLASSIFY_ENDPOINT_UNSUPPORTED = (
    "--classify-model needs an OpenAI-compatible endpoint; {base} resolves to "
    "the {api_format} format."
)
IMG_ENDPOINT_UNVERIFIED = (
    "{model} at {base} did not read the probe image ({verdict}); image steps "
    "are skipped this run."
)
# Not the lead's text: a base given without the model it is for.
IMG_BASE_WITHOUT_MODEL = (
    "--img-base-url names where --img-model is served, and no --img-model "
    "was given. Name the model too, or drop --img-base-url."
)
CLASSIFY_BASE_WITHOUT_MODEL = (
    "--classify-base-url names where --classify-model is served, and no "
    "--classify-model was given. Name the model too, or drop "
    "--classify-base-url."
)

IMG_OFF = "none"

# TypeSafe's System One models (docs.typesafe.ai/models, read 260923): the
# aliases `jev-latest` (-> jev-1.13.0) and `jev-preview`, and versioned ids
# such as `jev-1.13.0`, all at one endpoint. The literal `jev` means the
# default alias; any `jev-*` id, or a gateway's namespaced id whose last
# segment is one (`typesafe-ai/jev`), is passed through verbatim.
JEV_FORMAT = "jev"
JEV_ALIAS = "jev"
JEV_DEFAULT_MODEL = "jev-latest"
JEV_DEFAULT_BASE = "https://api.typesafe.ai"
JEV_HOST_SUFFIX = "typesafe.ai"
# Never BBM_API_KEY or a vendor's variable: those are translation keys, and
# sending one to TypeSafe would hand a credential to a host that never
# issued it. TYPESAFE_API_KEY is the name TypeSafe's own SDK reads.
JEV_ENV_KEYS = ("JEV_API_KEY", "TYPESAFE_API_KEY")
# The request path TypeSafe serves (docs.typesafe.ai/api, read 260924).
JEV_PATH = "/v1/systemone"
# A base already ending here is posted to verbatim.
JEV_WIRE_PATH = "/systemone"
# Cloudflare AI Gateway in front of TypeSafe (developers.cloudflare.com/
# ai-gateway/configuration/custom-providers/, read 260929): a custom provider
# whose base_url is https://api.typesafe.ai, asked at
# https://gateway.ai.cloudflare.com/v1/{account_id}/{gateway_id}/custom-{slug};
# the gateway forwards everything after `custom-{slug}` to base_url, so
# `jev_request_url`'s `/v1/systemone` reaches TypeSafe's own path. An
# authenticated gateway takes its token in `cf-aig-authorization`, and may
# hold the provider key itself (BYOK), when no Authorization is needed.
CF_AIG_HOST = "gateway.ai.cloudflare.com"
CF_AIG_ENV_KEY = "CF_AIG_TOKEN"


@dataclass(frozen=True)
class EndpointChoice:
    """One endpoint as resolved: what to call, where, with which key.

    `source` is where the choice came from (cli, provider, run, off);
    `own_base` whether the address is the choice's own rather than the
    run's. `key` is None when the caller asked not to resolve one (a dry
    run, which needs no credentials).
    """

    model: str
    api_base: str
    key: str
    api_format: str
    source: str
    own_base: bool = False

    models: tuple = ()
    # The old variable list is part of the 1.3.4 bundle digest. Only
    # paired_keys may actually be read, even on an old provider route.
    provider_keys: tuple = ()
    paired_keys: tuple = ()
    implicit_gateway: bool = False
    environment_base: bool = False
    env_key_only: bool = False

    @property
    def named_route(self):
        return ROUTE_DICT.get(self.model) if len(self.models) == 1 else None

    @property
    def translator_class(self):
        return self.named_route or FORMAT_DICT.get(self.api_format)

    def bind_run_key(self, explicit, legacy_keys=()):
        # All old aliases already have their vendor variable in FORMAT_ENV_KEYS.
        # Do not promote it ahead of BBM_API_KEY or bypass address checks.
        key = resolve_api_key(
            self.api_format,
            explicit,
            self.api_base,
            self.paired_keys,
            env_key_only=self.env_key_only,
        )
        return replace(self, key=key)

    def identity_fields(self, explicit_key):
        """The effective settings recorded in a bundle, never credential values."""
        endpoint = {"api_format": self.api_format, "models": list(self.models)}
        if (
            self.api_format in LLM_FORMATS and self.api_format != "codex"
        ) or self.api_format == "customapi":
            endpoint["api_base"] = (
                "" if self.implicit_gateway or self.environment_base else self.api_base
            )
        if self.api_format in FORMAT_ENV_KEYS and not explicit_key:
            restricted = _exclusive_keys(
                self.api_format, self.api_base, self.paired_keys, self.env_key_only
            )
            endpoint["key_variables"] = list(
                self.provider_keys + _format_env_keys(self.api_format)
                if restricted is None
                else restricted
            )
        return endpoint

    def where(self):
        """The address to print: the base, or the format's own host."""
        return (
            public_address(self.api_base)
            or f"the {self.api_format} endpoint's default host"
        )

    def describe(self):
        return f"{self.model} at {self.where()} ({self.source})"


def run_choice(model, api_base, key, api_format):
    """The run's own endpoint, as the other two chains fall back to it."""
    return EndpointChoice(
        model=model or "",
        api_base=api_base or "",
        key=key,
        api_format=api_format,
        source=SOURCE_RUN,
    )


def _host(api_base):
    return (urlparse(api_base or "").hostname or "").lower()


def _host_in(api_base, suffix):
    """Whether `api_base`'s host is `suffix` or a subdomain of it."""
    host = _host(api_base)
    return host == suffix or host.endswith("." + suffix)


def _base_path(api_base):
    return (urlparse(api_base or "").path or "").rstrip("/").lower()


def _is_jev_id(model):
    """A TypeSafe Jev id: the last segment is `jev` or starts with `jev-`
    (a gateway namespaces it: `typesafe-ai/jev`)."""
    last = (model or "").strip().lower().rsplit("/", 1)[-1]
    return last == JEV_ALIAS or last.startswith(JEV_ALIAS + "-")


def is_jev_wire(model, api_base=""):
    """Whether (model, base) speaks the Jev wire format (packet J, 260924).

    The model id's last segment is `jev` or starts with `jev-` (a gateway
    namespaces it: `typesafe-ai/jev`); or the base's host is typesafe.ai
    (or a subdomain); or the base's path ends at `/systemone`.
    """
    return (
        _is_jev_id(model)
        or _host_in(api_base, JEV_HOST_SUFFIX)
        or _base_path(api_base).endswith(JEV_WIRE_PATH)
    )


def jev_default_base(model):
    """The address a Jev-wire id is asked at when no base is given, or None:
    the official Jev for a `jev`/`jev-*` id (a gateway's `typesafe-ai/jev`
    included)."""
    return JEV_DEFAULT_BASE if _is_jev_id(model) else None


def jev_request_url(api_base):
    """Where a Jev-wire request is posted (lead 260924, packet J fix round).

    No base: the official endpoint. A base already ending at `/systemone`:
    verbatim. Otherwise `/systemone` is appended after `/v1`, which is
    added unless the base already ends there.
    """
    base = (api_base or JEV_DEFAULT_BASE).strip().rstrip("/")
    path = _base_path(base)
    if path.endswith(JEV_WIRE_PATH):
        return base
    return base + (JEV_WIRE_PATH if path.endswith("/v1") else JEV_PATH)


def cf_aig_token(api_base):
    """The Cloudflare AI Gateway token for `api_base`: `CF_AIG_TOKEN`, read
    only for https://gateway.ai.cloudflare.com, else "" (Codex review
    260929: never over plain http)."""
    if _host(api_base) != CF_AIG_HOST or urlparse(api_base).scheme != "https":
        return ""
    return env.get(CF_AIG_ENV_KEY, "").strip()


def jev_env_keys(api_base):
    """The key variables read implicitly for a Jev-wire address: TypeSafe's
    own at a typesafe.ai host, none anywhere else."""
    return JEV_ENV_KEYS if _host_in(api_base, JEV_HOST_SUFFIX) else ()


# Where each format looks for a key when --key is absent. $BBM_API_KEY is the
# one this project asks for; the rest are the variables people already have
# exported for that vendor.
FORMAT_ENV_KEYS = {
    "openai": ("BBM_API_KEY", "OPENAI_API_KEY", "BBM_OPENAI_API_KEY"),
    "anthropic": ("BBM_API_KEY", "ANTHROPIC_API_KEY", "BBM_CLAUDE_API_KEY"),
    "gemini": ("BBM_API_KEY", "BBM_GOOGLE_GEMINI_KEY", "GEMINI_API_KEY"),
    "qwen": ("BBM_API_KEY", "BBM_QWEN_API_KEY", "DASHSCOPE_API_KEY"),
    "groq": ("BBM_API_KEY", "BBM_GROQ_API_KEY", "GROQ_API_KEY"),
    "xai": ("BBM_API_KEY", "BBM_XAI_API_KEY", "XAI_API_KEY"),
    "litellm": ("BBM_API_KEY", "BBM_LITELLM_API_KEY", "LITELLM_MASTER_KEY"),
    "caiyun": ("BBM_API_KEY", "BBM_CAIYUN_API_KEY"),
    "deepl": ("BBM_API_KEY", "BBM_DEEPL_API_KEY"),
}

# Formats that will not work at all without a credential. The others are
# public endpoints (google, deeplfree, tencent) or carry their own address
# instead of a key (customapi).
FORMATS_REQUIRING_KEY = (
    "openai",
    "anthropic",
    "gemini",
    "qwen",
    "groq",
    "xai",
    # a proxy on this machine authenticates nobody, and is_local_endpoint
    # answers that before this list is consulted
    "litellm",
    "caiyun",
    "deepl",
)

LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1", "0.0.0.0", "host.docker.internal")

# LLM formats that can resolve a model on their own, so --model is optional.
MODEL_OPTIONAL_FORMATS = ("codex",)

# The model a format falls back to when the command names none. The anthropic
# format asks for an id; the other three name what their own route used to
# run by default, so `--api_format gemini` alone is a working command.
DEFAULT_MODELS = {
    "openai": "gpt-6-luna",
    "gemini": "gemini-flash-latest",
    "qwen": "qwen-mt-turbo",
}

# One id each endpoint actually serves, for the "--model is required"
# message. Naming a model from the wrong vendor there sends the reader to
# an id that endpoint will refuse.
MODEL_EXAMPLES = {
    "anthropic": "claude-sonnet-4-6",
    "groq": "llama-3.3-70b-versatile",
    "xai": "grok-4.3",
    "litellm": "<the model_name in your proxy's config>",
}


def infer_api_format(api_base, model="", *, default="openai"):
    """Which wire format the endpoint speaks, guessed from host then model.

    The host is the stronger signal: a gateway serves Claude models over the
    OpenAI shape too. Only without an endpoint does the model id decide, and
    there `claude` or `anthropic` in it means Anthropic. `--api_format`
    overrides both.
    """
    name = (model or "").strip().lower()
    if api_base:
        host = (urlparse(api_base).hostname or "").lower()
        official = host == "anthropic.com" or host.endswith(".anthropic.com")
        return "anthropic" if official else "openai"
    if "claude" in name or "anthropic" in name:
        return "anthropic"
    return default


# Endpoint paths people paste in along with the base. The SDKs build these
# themselves, so a base carrying one produces /v1/chat/completions/chat/completions.
_ENDPOINT_SUFFIXES = ("/chat/completions", "/messages", "/completions")


def normalize_api_base(api_base, api_format):
    """Trim a pasted request path off `--api_base`.

    Copying the URL out of a provider's docs or a curl line is the common
    way to get this flag, and those URLs end at the endpoint rather than the
    base. Trailing slashes go too, so `.../v1/` and `.../v1` are one thing.

    Only for the SDK-backed formats, which build the request path themselves.
    `customapi` posts to this URL verbatim, so a path is the address, not
    noise to strip.
    """
    if not api_base or api_format not in LLM_FORMATS:
        return api_base
    base = api_base.strip().rstrip("/")
    for suffix in _ENDPOINT_SUFFIXES:
        if base.lower().endswith(suffix):
            base = base[: -len(suffix)].rstrip("/")
            break
    return base


def is_local_endpoint(api_base):
    if not api_base:
        return False
    return (urlparse(api_base).hostname or "").lower() in LOCAL_HOSTS


def _format_env_keys(api_format):
    return FORMAT_ENV_KEYS.get(api_format, ("BBM_API_KEY",))


# SDK defaults aren't necessarily written on the command line. Keep the
# stored identity of an omitted base unchanged, but compare actual destinations.
_VENDOR_BASES = {
    **FORMAT_DEFAULT_BASES,
    "openai": "https://api.openai.com/v1",
    "anthropic": "https://api.anthropic.com",
    "gemini": "https://generativelanguage.googleapis.com",
    "qwen": "https://dashscope.aliyuncs.com/compatible-mode/v1",
}


_SDK_PAIRS = {
    "openai": ("OPENAI_BASE_URL", "OPENAI_API_KEY"),
    "anthropic": ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY"),
    "gemini": ("GOOGLE_GEMINI_BASE_URL", "GEMINI_API_KEY"),
}


def _sdk_address(api_format, *, announce=False):
    if api_format not in _SDK_PAIRS:
        return ""
    name = _SDK_PAIRS[api_format][0]
    raw = env.get(name)
    if not raw:
        return ""
    base = raw.strip().rstrip("/")
    # The Anthropic SDK adds /v1 itself. Do not let the translator print
    # an unmasked URL while trimming the redundant suffix.
    if api_format == "anthropic":
        base = normalize_api_base(base, api_format).removesuffix("/v1")
    try:
        parsed = urlparse(base)
        if not parsed.hostname or parsed.scheme not in ("http", "https"):
            raise ValueError
        parsed.port
    except ValueError:
        if announce:
            raise SystemExit(f"{name} must name an HTTP(S) endpoint.") from None
        return ""
    if announce:
        endpoint_notice(f"Using {escape(public_address(base))} from {name}.")
    return base


# These translators send to fixed recipients, even if a base URL was supplied.
_FIXED_KEY_ENDPOINTS = {
    "caiyun": "https://api.interpreter.caiyunai.com/v1/translator",
    "deepl": "https://dpl-translator.p.rapidapi.com/translate",
}


def _exclusive_keys(api_format, api_base, paired_keys, env_key_only):
    """Return the permitted variables, or None for the legacy key order."""
    if api_format in _FIXED_KEY_ENDPOINTS:
        return _format_env_keys(api_format)
    # A pasted gateway URL, like a named entry, must not consume the global key.
    if api_base and api_format in LLM_FORMATS and api_format != "codex":
        address = urlparse(api_base)
        if (address.hostname or "").rstrip(".") == "xindu.xyz":
            if address.scheme == "https" and address.netloc.lower() in (
                "xindu.xyz",
                "xindu.xyz:443",
            ):
                return ("XINDU_API_KEY",)
            return ()
    if env_key_only:
        return tuple(paired_keys)
    return None


def _sdk_key_allowed(name, api_format, api_base):
    # A vendor fallback (including a shipped provider's env_key) must not
    # repurpose the credential of a gateway selected in the environment.
    if name == "XINDU_API_KEY":
        return _exclusive_keys(api_format, api_base, (), False) == (name,)
    for vendor, (variable, key) in _SDK_PAIRS.items():
        if name == key and env.get(variable):
            paired = _sdk_address(vendor)
            return bool(paired) and _same_address(api_base, api_format, paired, vendor)
    return True


def _vendor_keys(api_format, api_base):
    # A local address is matched like any other: a LiteLLM proxy at its
    # default port and a gateway named by the SDK's base variable each have
    # a key of their own. A local server that is neither gets none.
    names = []
    # A sidecar speaking the OpenAI wire may be at another vendor's
    # official base. The wire alone is never a credential binding.
    if not api_base:
        vendors = [api_format]
    else:
        vendors = [
            vendor
            for vendor, base in _VENDOR_BASES.items()
            if _same_address(api_base, api_format, base, vendor)
        ]
        if _same_address(api_base, api_format, ORCAROUTER_API_BASE, "openai"):
            names.append("BBM_ORCAROUTER_API_KEY")
        paired = _sdk_address(api_format)
        if (
            api_format not in vendors
            and paired
            and _same_address(api_base, api_format, paired, api_format)
        ):
            names.append(_SDK_PAIRS[api_format][1])
    for vendor in vendors:
        names.extend(name for name in _format_env_keys(vendor) if name != "BBM_API_KEY")
    return tuple(dict.fromkeys(names))


def resolve_api_key(
    api_format,
    explicit_key,
    api_base,
    extra_env_keys=(),
    *,
    flag="--key",
    env_key_only=False,
):
    """Only entry variables already paired with this address may be supplied as extras."""
    if explicit_key:
        return explicit_key
    if api_format not in FORMAT_ENV_KEYS:
        return ""
    names = _exclusive_keys(api_format, api_base, extra_env_keys, env_key_only)
    if names is None:
        names = tuple(extra_env_keys)
        if flag == "--key":
            names += ("BBM_API_KEY",)
        names += _vendor_keys(api_format, api_base)
    names = tuple(
        name
        for name in dict.fromkeys(names)
        if _sdk_key_allowed(name, api_format, api_base)
    )
    for name in names:
        if env.get(name, "").strip():
            return env[name]
    recipient = _FIXED_KEY_ENDPOINTS.get(api_format, api_base)
    if is_local_endpoint(recipient):
        return "local"
    if api_format in FORMATS_REQUIRING_KEY:
        address = public_address(
            _entry_address(recipient or _VENDOR_BASES.get(api_format), api_format)
        )
        hint = f" or set {', '.join(names)}" if names else ""
        raise SystemExit(
            f"No API key for the {api_format} endpoint. At {address}, pass {flag}{hint}."
        )
    return ""


def _entry_address(api_base, api_format):
    """The 1.3.4 address token, retained for saved provider identities."""
    base = (api_base or FORMAT_DEFAULT_BASES.get(api_format, "")).rstrip("/")
    return base or f"the {api_format} endpoint's own host"


def _named_base(models):
    if len(models) == 1 and models[0].lower() in ROUTE_DICT:
        return ORCAROUTER_API_BASE
    return ""


def apply_provider(options):
    """Fill in the endpoint flags `--provider` covers, and name its key variable.

    Only what the command left out: a provider is a shorthand for flags, so
    every flag actually typed outranks it. Returns the variables to consult
    for the key, ahead of the format's conventional ones — the entry names
    the endpoint being called, so its own variable is the right one.
    """
    if not options.provider:
        return ()
    try:
        route = resolve_provider(options.provider)
    except ValueError as err:
        raise SystemExit(str(err))
    # The entry's image and classify endpoints (`img_*`, `classify_*`) are
    # read by `book_maker.endpoints`, after the run's own is settled.
    options.provider_route = route
    # The entry's key belongs to the entry's *address*, and travels only as
    # far as that address does. Either flag can move it: --api_base says so
    # outright, and --api_format moves an entry that has no base_url of its
    # own, because then the format is what supplies the address. Asking for
    # another wire format at the entry's own gateway moves nothing, and
    # there the key is still the right one.
    entry_base = route.api_base or _named_base(route.models)
    models = named_models(options) or route.models
    entry_address = _entry_address(entry_base, route.api_format)
    run_address = _entry_address(
        options.api_base or route.api_base or _named_base(models),
        options.api_format or route.api_format,
    )
    entry_endpoint_kept = run_address == entry_address
    options.api_format = options.api_format or route.api_format
    options.api_base = options.api_base or route.api_base
    # Prices are the entry's to know and the meter's to apply; they ride
    # on the options until the translator exists.
    options.price_table = (
        PriceTable(route.prices, route.currency) if route.prices else None
    )
    # The codex sidecar is not the entry's HTTP endpoint: it ignores the
    # entry's base and key and resolves its own default model, so a provider's
    # model list is not its to take. On that route a model comes only from an
    # explicit --model/--model_list.
    if (
        route.models
        and not options.model
        and not options.model_list
        and options.api_format != "codex"
    ):
        # One model belongs in --model; several rotate, first one first.
        if len(route.models) == 1:
            options.model = route.models[0]
        else:
            options.model_list = ",".join(route.models)
    if not entry_endpoint_kept:
        return ()
    return (route.env_key,) if route.env_key else ()


def named_models(options):
    """The models the command names, in the order it named them."""
    return [
        name.strip()
        for name in (
            options.model_list.split(",")
            if options.model_list
            else [options.model or ""]
        )
        if name.strip()
    ]


def resolve_run_endpoint(options):
    """Resolve a run without reading any key or constructing a translator.

    `options.api_base` is left holding the address the run will use.

    Order matters: `--provider` is shorthand for flags the command left out,
    so it is applied only after everything the command itself said — a route
    the model name selected included.
    """
    # A model may be named once, in either flag. Accepting both would leave
    # two answers to "which model is this run using".
    if options.model and options.model_list:
        raise SystemExit(
            "Name the model once: --model for a single model, --model_list "
            "only to rotate across several."
        )
    model_names = named_models(options)

    # A model name that selects a route says where the request goes, so a
    # provider entry must not capture it. `--model orcarouter` is upstream's
    # OrcaRouter route: its class carries the gateway's address and its
    # smart-routing model, and the key comes from BBM_ORCAROUTER_API_KEY.
    if _named_base(model_names):
        return _run_endpoint(
            options,
            [model_names[0].lower()],
            "openai",
            ("BBM_ORCAROUTER_API_KEY",),
        )
    # `--model codex` is rewritten to `--api_format codex` by the legacy shim;
    # `--model_list` is not, so a bare `codex` here came from --model_list and
    # names the route, not a model to rotate to. Say what to type instead of
    # sending `codex` on as a model id the endpoint will refuse.
    if (
        options.model_list
        and len(model_names) == 1
        and model_names[0].lower() == "codex"
    ):
        raise SystemExit(
            "--model_list codex names the codex route, not a model. Use "
            "--api_format codex instead, and --model only to name a model on it."
        )

    provider_env_keys = apply_provider(options)
    if not model_names:
        # the entry names the models when the command named none
        model_names = named_models(options)

    api_format = options.api_format or infer_api_format(
        options.api_base, model_names[0] if model_names else ""
    )
    # A format that stands for one vendor's endpoint carries its address, so
    # the format alone is a complete route. Filled in here rather than left
    # to the translator, so everything downstream — the local-endpoint check
    # that skips the key, and the record the output file keeps — sees the
    # address the run will actually call.
    if not model_names and api_format in DEFAULT_MODELS:
        model_names = [DEFAULT_MODELS[api_format]]
    return _run_endpoint(options, model_names, api_format, provider_env_keys)


def _run_endpoint(options, models, api_format, provider_keys):
    gateway = _named_base(models)
    implicit = bool(gateway and not options.api_base)
    configured = options.api_base or gateway or FORMAT_DEFAULT_BASES.get(api_format, "")
    sdk_base = "" if configured else _sdk_address(api_format, announce=True)
    options.api_base = sdk_base or normalize_api_base(configured, api_format)
    if configured and not options.api_base:
        raise SystemExit("--api_base must name an endpoint.")
    paired_keys = ()
    provider = getattr(options, "provider_route", None)
    if provider:
        base = provider.api_base or _named_base(provider.models)
        if _same_address(options.api_base, api_format, base, provider.api_format):
            paired_keys = (provider.env_key,) if provider.env_key else ()
        else:
            entry_address = _entry_address(base, provider.api_format)
            run_address = _entry_address(options.api_base, api_format)
            endpoint_notice(
                f"[bold yellow]Warning:[/bold yellow] provider "
                f"{options.provider} names {public_address(entry_address)}, but this run calls "
                f"{public_address(run_address)}; its key variable is not read for another endpoint."
            )
    elif gateway and _same_address(options.api_base, api_format, gateway, "openai"):
        paired_keys = provider_keys
    return EndpointChoice(
        model=next(iter(models), ""),
        api_base=options.api_base or "",
        implicit_gateway=implicit,
        environment_base=bool(sdk_base),
        key=None,
        api_format=api_format,
        source=SOURCE_RUN,
        models=tuple(models),
        provider_keys=provider_keys,
        paired_keys=paired_keys,
        env_key_only=bool(paired_keys and provider and provider.env_key_only),
    )


def resolve_endpoint(options):
    """The legacy CLI tuple; resolution still fills in the options."""
    choice = resolve_run_endpoint(options)
    return list(choice.models), choice.api_format, choice.paired_keys


def _same_address(base_a, format_a, base_b, format_b):
    """Whether two (base, format) pairs call one host (see `_entry_address`).

    A written base is compared as the OpenAI shape normalises it (the
    `/chat/completions` tail is noise); an empty one stands for its
    format's own host."""

    def where(base, api_format):
        base = normalize_api_base(base or _VENDOR_BASES.get(api_format, ""), "openai")
        if format_a == format_b == "anthropic":
            base = base.removesuffix("/v1").rstrip("/")
        return _entry_address(base, api_format)

    return where(base_a, format_a) == where(base_b, format_b)


def _bound_env_key(provider, model, sidecar_base, env_key):
    """`(env_key, base, format)`: the entry's key variable and the address
    it belongs to, read from the entry alone -- its own `*_base_url`, else
    the address its model resolves to without one (jev's default host),
    else the entry's `base_url` (lead ruling 260923, Codex review: a key is
    bound to an address, and a run's `--api_base` does not move it)."""
    if not env_key or provider is None:
        return None
    if sidecar_base:
        return env_key, sidecar_base, infer_api_format(sidecar_base, model)
    default = jev_default_base(model)
    if default:
        return env_key, default, JEV_FORMAT
    return (
        env_key,
        provider.api_base or _named_base(getattr(provider, "models", ())),
        provider.api_format,
    )


def _key(explicit, bound, choice, run, with_key, flag):
    """The key for `choice`; never one resolved for another host.

    Lead ruling 260923 (Codex review, finding 1): the flag's key; else the
    run's key when the choice calls the run's *effective* address (after
    any `--api_base`); else the provider entry's key variable when the
    choice calls the address that variable belongs to (`bound`); else what
    the choice's format reads from the environment. For the Jev wire
    (finding 2, extended by packet J): `JEV_API_KEY` / `TYPESAFE_API_KEY`
    are read *implicitly* only at a typesafe.ai host, and never the run's
    key; an authenticated Cloudflare gateway (`CF_AIG_TOKEN` set) may hold
    the key itself, when none is sent; anywhere else the key is named
    explicitly -- by the flag, or by a
    provider entry whose `*_env_key` names the variable for the entry's own
    address (a gateway entry naming `JEV_API_KEY` for its gateway is that
    explicit naming, and is honoured: lead 260924, Codex re-verify).
    """
    if not with_key:
        return None
    if explicit:
        return explicit
    bound_here = bound is not None and _same_address(
        choice.api_base, choice.api_format, bound[1], bound[2]
    )
    if choice.api_format == JEV_FORMAT:
        names = (
            (bound[0],)
            if bound_here
            and _sdk_key_allowed(bound[0], choice.api_format, choice.api_base)
            else ()
        ) + jev_env_keys(choice.api_base)
        found = next((env[n] for n in names if env.get(n)), "")
        if found:
            return found
        if cf_aig_token(choice.api_base):
            # an authenticated Cloudflare gateway holding the key (BYOK)
            return ""
        where = (
            f"Pass {flag}, or set one of: {', '.join(names)}."
            if names
            else f"Pass {flag}: {choice.where()} is not a typesafe.ai "
            f"address, so {' and '.join(JEV_ENV_KEYS)} are not sent there."
        )
        if _host(choice.api_base) == CF_AIG_HOST:
            where += (
                f" For a gateway that stores the key, set {CF_AIG_ENV_KEY} "
                "to the gateway's token."
            )
        raise SystemExit(
            f"No API key for the jev classifier at {choice.where()}. {where}"
        )
    if run.key and _same_address(
        choice.api_base, choice.api_format, run.api_base, run.api_format
    ):
        return run.key
    return resolve_api_key(
        choice.api_format,
        None,
        choice.api_base,
        (bound[0],) if bound_here else (),
        flag=flag,
    )


def _choose(model, base, run, source, *, image):
    """The endpoint (format and base) for `model`, before the key."""
    unsupported = IMG_ENDPOINT_UNSUPPORTED if image else CLASSIFY_ENDPOINT_UNSUPPORTED
    # An address of its own speaks the format it resolves to, jev included
    # (lead ruling 260923, Codex finding 2): a jev id at an Anthropic-shaped
    # address is refused like any other model there.
    api_format = infer_api_format(base, model) if base else None
    if base and api_format != "openai":
        raise SystemExit(
            unsupported.format(base=public_address(base), api_format=api_format)
        )
    if base and not normalize_api_base(base, api_format):
        flag = "--img-base-url" if image else "--classify-base-url"
        raise SystemExit(f"{flag} must name an endpoint.")
    if is_jev_wire(model, base):
        if image:
            raise SystemExit(
                unsupported.format(
                    base=public_address(base) or JEV_DEFAULT_BASE, api_format=JEV_FORMAT
                )
            )
        if not base:
            base = jev_default_base(model)
        if model.strip().lower() == JEV_ALIAS:
            model = JEV_DEFAULT_MODEL
        base, api_format, own = base.rstrip("/"), JEV_FORMAT, True
    elif base:
        base = normalize_api_base(base, api_format)
        own = not _same_address(base, api_format, run.api_base, run.api_format)
    elif not image and run.api_format not in LLM_FORMATS:
        # A run on a fixed engine (google, deepl ...) has no model to ask, so
        # a classify model named without an address speaks the format its id
        # implies, at that format's own host (lead ruling 260923, Codex
        # finding 4: `--api_format google --classify-model gpt-5.6-luna`
        # classifies on OpenAI). Only the OpenAI shape carries the schema
        # channel.
        api_format = infer_api_format("", model)
        base = _sdk_address(api_format, announce=True) if api_format == "openai" else ""
        if api_format != "openai":
            raise SystemExit(
                unsupported.format(
                    base=base or f"the {api_format} endpoint", api_format=api_format
                )
            )
        own = True
    else:
        # The run's endpoint with another model. Its format has to have the
        # channel the step asks through: images only on the OpenAI shape;
        # classification on any route that can be asked a question.
        if image and not _reads_images(run.api_format):
            raise SystemExit(
                unsupported.format(base=run.where(), api_format=run.api_format)
            )
        base, api_format, own = run.api_base, run.api_format, False
    return EndpointChoice(
        model=model,
        api_base=base,
        key=None,
        api_format=api_format,
        source=source,
        own_base=own,
    )


def _reads_images(api_format):
    from book_maker.translator import FORMAT_DICT

    cls = FORMAT_DICT.get(api_format)
    return cls is not None and hasattr(cls, "structured_json_with_image")


def resolve_image_endpoint(options, run, provider, *, with_key=True):
    """The image endpoint, or None when image steps are off.

    `options` carries `img_model`, `img_base_url`, `img_key`; `run` is the
    run's `EndpointChoice`; `provider` the `ProviderRoute` or None.
    """
    return _resolve("img", options, run, provider, with_key)


def resolve_classify_endpoint(options, run, provider, *, with_key=True):
    """The classify endpoint: cli, else the provider entry, else the run's.

    Never None: the run's own translator is the last link, as it always
    was. `options.classify_model` is either spelling of the flag
    (`--plan-classify-model` is the old name).
    """
    return _resolve("classify", options, run, provider, with_key)


def _resolve(kind, options, run, provider, with_key):
    """One chain (`kind` "img" or "classify"): the `--{kind}-*` flags, else
    the provider entry's `{kind}_*` fields, else off (img) or the run's own
    endpoint (classify)."""
    image = kind == "img"
    model = (getattr(options, f"{kind}_model", None) or "").strip()
    base = (getattr(options, f"{kind}_base_url", None) or "").strip()
    explicit_key = getattr(options, f"{kind}_key", None) or ""
    if image and model.lower() == IMG_OFF:
        return None
    if base and not model:
        raise SystemExit(
            IMG_BASE_WITHOUT_MODEL if image else CLASSIFY_BASE_WITHOUT_MODEL
        )
    bound = None
    entry_model = getattr(provider, f"{kind}_model", "")
    if entry_model:
        entry_base = getattr(provider, f"{kind}_base_url")
        bound = _bound_env_key(
            provider, entry_model, entry_base, getattr(provider, f"{kind}_env_key")
        )
    if model:
        source = SOURCE_CLI
    elif entry_model:
        model, base = entry_model, entry_base
        source = SOURCE_PROVIDER
    else:
        return None if image else run
    choice = _choose(model, base, run, source, image=image)
    key = _key(explicit_key, bound, choice, run, with_key, f"--{kind}-key")
    return replace(choice, key=key)


def request_extras(options):
    """`{"extra_body": {...}, "extra_headers": {...}}` from the run's
    `--extra_body` / `--extra_headers`, each a JSON object; SystemExit
    naming the flag for anything else (bad JSON, not an object, a header
    value that is not a string)."""
    import json

    extras = {}
    for flag, dest in (
        ("--extra_body", "extra_body"),
        ("--extra_headers", "extra_headers"),
    ):
        raw = getattr(options, dest, None)
        if not raw:
            continue
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as ex:
            raise SystemExit(f"invalid JSON in {flag}: {ex}")
        if not isinstance(parsed, dict):
            # A list or a bare string would be accepted by the SDK and
            # rejected by the endpoint, one paid request later.
            raise SystemExit(
                f"{flag} must be a JSON object, not {type(parsed).__name__}."
            )
        extras[dest] = parsed
    if "extra_headers" in extras and not all(
        isinstance(v, str) for v in extras["extra_headers"].values()
    ):
        # httpx raises on a non-string header value, deep in the first
        # request rather than here.
        raise SystemExit("--extra_headers values must all be strings.")
    return extras


def apply_run_extras(translator, options, *, extras=True):
    """The run's request options on `translator`, each where the route
    carries it: the price table (the bar shows what was spent), `--no-
    thinking`, and, with `extras`, `--extra_body` / `--extra_headers`
    (`request_extras`, whose SystemExit propagates). Returns the extras
    set, {} when none were."""
    prices = getattr(options, "price_table", None)
    if prices is not None and hasattr(translator, "usage"):
        translator.usage.prices = prices
    carries = getattr(translator, "SUPPORTS_REQUEST_EXTRAS", False)
    if getattr(options, "no_thinking", False) and carries:
        translator.no_thinking = True
    if not (extras and carries):
        return {}
    found = request_extras(options)
    if found:
        translator.set_request_extras(**found)
    return found


def build_translator(choice, options, language, prompt_config=None):
    """A translator instance for `choice`, built the way the loaders build one.

    The same constructor arguments a loader passes that matter outside
    translation (temperature, source language, the prompt sections, the
    session budget a classifier conversation rolls over at), the model list
    of the one model, and the run's request options (`apply_run_extras`):
    its prices and `--no-thinking` where the route carries it, and
    `--extra_body` / `--extra_headers` only on the run's own address: a
    header block is where a gateway's credential goes, and it must not
    travel to another host.
    """
    from book_maker.translator import FORMAT_DICT
    from book_maker.utils import prompt_config_to_kwargs

    cls = FORMAT_DICT[choice.api_format]
    translator = cls(
        choice.key or "",
        language,
        api_base=choice.api_base or None,
        context_compact_at=getattr(options, "context_compact_at", None),
        no_context_compact=getattr(options, "no_context_compact", False),
        temperature=getattr(options, "temperature", 1.0),
        source_lang=getattr(options, "source_lang", "auto"),
        **prompt_config_to_kwargs(prompt_config),
    )
    apply_run_extras(translator, options, extras=not choice.own_base)
    if getattr(options, "quiet", False) and hasattr(translator, "quiet"):
        translator.quiet = True
    if choice.model:
        translator.set_model_list([choice.model])
    return translator


def build_classifier(choice, run_translator, options, language, prompt_config=None):
    """The run's `Classifier`, from its classify choice.

    The run's own choice asks the run's translator, as plan mode always did.
    A named model gets a translator of its own (`build_translator`), so its
    requests are metered apart and reported on their own line. `jev` has
    only its own backend.
    """
    from book_maker.classifier import Classifier, JevBackend

    if choice is None or choice.source == SOURCE_RUN:
        return Classifier(
            run_translator,
            None,
            source=SOURCE_RUN,
            base=getattr(choice, "api_base", None) or None,
        )
    if choice.api_format == JEV_FORMAT:
        return Classifier(
            None,
            choice.model,
            backends=[
                JevBackend(
                    choice.model,
                    choice.key,
                    choice.api_base,
                    min_confidence=getattr(options, "classify_min_confidence", None),
                )
            ],
            source=choice.source,
            base=choice.api_base,
            separate=True,
        )
    translator = build_translator(choice, options, language, prompt_config)
    return Classifier(
        translator,
        choice.model or None,
        source=choice.source,
        base=choice.api_base or None,
        separate=True,
    )
