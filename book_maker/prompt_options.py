"""Read and validate the prompt selected for a translation run."""

import json
import os
from string import Formatter

from rich import print

from book_maker.prompt_file import parse_prompt_markdown
from book_maker.translator.chatgptapi_translator import (
    PROMPT_ENV_MAP as CHATGPT_PROMPT_ENV_MAP,
)
from book_maker.translator.gemini_translator import (
    PROMPT_ENV_MAP as GEMINI_PROMPT_ENV_MAP,
)

# Everything a `user` template may name in braces. The run fills these three
# and nothing else, so a template naming a fourth is a run that dies on
# `str.format` mid-book — which is why `parse_prompt_arg` dry-runs the format
# before anything is paid for.
MISSING_TEXT_FIELD = "prompt must contain `{text}`"
USER_TEMPLATE_PLACEHOLDERS = ("text", "language", "crlf")


def _unfillable(field):
    known = ", ".join(f"{{{name}}}" for name in USER_TEMPLATE_PLACEHOLDERS)
    return ValueError(
        f"prompt's `user` template names {{{field}}}, which no run can fill. "
        f"The placeholders are {known}; for a literal brace write "
        f"`{{{{` and `}}}}`."
    )


def _unusable(reason):
    return ValueError(
        f"prompt's `user` template is not a usable format string ({reason}); "
        f"for a literal brace write `{{{{` and `}}}}`."
    )


def check_user_placeholders(template):
    """Refuse a `user` template naming something this run cannot fill.

    `{text}` is required and `{language}`/`{crlf}` are offered; anything else
    in braces used to surface from inside the translator, on the first
    request, after the book had been opened and the endpoint paid. A brace
    meant literally is written `{{`, and this sentence says so.

    The fields are read out of the template rather than inferred from what
    `str.format` throws, because what it throws depends on the shape: a bare
    `{name}` is a KeyError, `{0}` an IndexError, and `{language.name}` or
    `{text[0]}` — reaching for an attribute or an item of the string we fill
    in — an AttributeError or a TypeError that names neither the placeholder
    nor the template it came from. Reading the fields answers all of them the
    same way, by name.
    """
    try:
        fields = [f for _, f, _, _ in Formatter().parse(template) if f is not None]
    except ValueError as e:
        raise _unusable(e) from e

    for field in fields:
        root = field.split(".")[0].split("[")[0]
        if field != root or root not in USER_TEMPLATE_PLACEHOLDERS:
            raise _unfillable(field)

    if "text" not in fields:
        raise ValueError(MISSING_TEXT_FIELD)

    # The fields are known good; this catches what is left — a format spec
    # the value cannot satisfy, like `{text:d}`.
    try:
        template.format(**dict.fromkeys(USER_TEMPLATE_PLACEHOLDERS, ""))
    except Exception as e:  # noqa: BLE001 - re-raised as the sentence above
        raise _unusable(e) from e


def parse_prompt_arg(prompt_arg, announce=True):
    """The `--prompt` argument as a config dict, or None.

    A template string, a JSON string, or a path to a `.json`, `.txt` or `.md`
    file. Every shape lands on the same validation and the same echo: the
    `.md` path used to return early with a line of its own, which is how it
    came to accept keys the JSON path refuses and to carry no `style` section
    at all.

    `announce` is off for the compatibility pass, which asks the same
    question earlier only to decide whether a row fires: the run's own
    "prompt config:" line must still be printed once, by the real call.
    """
    prompt = None
    if prompt_arg is None:
        return prompt

    # Case-insensitively: `--prompt Config.JSON` named a real file and was
    # silently translated with as a literal template.
    lowered = prompt_arg.lower()
    is_path_shaped = lowered.endswith((".json", ".txt", ".md"))

    if lowered.endswith(".md") and os.path.exists(prompt_arg):
        with open(prompt_arg, encoding="utf-8") as f:
            prompt = parse_prompt_markdown(f.read(), prompt_arg)
    elif not is_path_shaped:
        try:
            # user can define prompt by passing a json string
            # eg: --prompt '{"system": "You are a professional translator who translates computer technology books", "user": "Translate \`{text}\` to {language}"}'
            prompt = json.loads(prompt_arg)
        except json.JSONDecodeError:
            # if not a json string, treat it as a template string
            prompt = {"user": prompt_arg}
    elif os.path.exists(prompt_arg):
        if lowered.endswith(".txt"):
            # if it's a txt file, treat it as a template string
            with open(prompt_arg, encoding="utf-8") as f:
                prompt = {"user": f.read()}
        else:
            # if it's a json file, treat it as a json object
            # eg: --prompt prompt_template.json
            with open(prompt_arg, encoding="utf-8") as f:
                prompt = json.load(f)
    else:
        raise FileNotFoundError(f"{prompt_arg} not found")

    # Shape first, then contents. The `{text}` check used to run first and
    # subscript `prompt["user"]` before anything had established there was a
    # `user` key, so `--prompt '{"system": "be terse"}'` — a plausible typo,
    # the section being the only one someone might think stands alone — died
    # on a KeyError traceback instead of the sentence written for it below.
    if prompt is None or not isinstance(prompt, dict):
        raise ValueError("prompt must be an object carrying a `user` key")

    if not prompt.get("user"):
        raise ValueError("prompt must contain the key of `user`")

    if (prompt.keys() - set(PROMPT_SECTIONS)) != set():
        raise ValueError(
            "prompt can only contain the keys of `user`, `system` and `style`"
        )

    for section, value in prompt.items():
        if not isinstance(value, str):
            raise ValueError(f"prompt section {section} must be a string")
    check_user_placeholders(prompt["user"])

    if announce:
        print("prompt config:", prompt)
    return prompt


def read_prompt_config(prompt_arg):
    """`--prompt` read once for the whole run: `(config, the error it raised)`.

    Carried rather than raised so the compatibility table can ask about the
    prompt without opening the file a second time and without pre-empting the
    refusal written for it: a malformed `--prompt` is still refused by
    `main`, by name, after the table has had its say.
    """
    if prompt_arg is None:
        return None, None
    try:
        return parse_prompt_arg(prompt_arg, announce=False), None
    except Exception as e:  # noqa: BLE001 - carried to main, re-raised there
        return None, e


# The order sections are named in, so two runs describe the same prompt the
# same way.
PROMPT_SECTIONS = ("user", "system", "style")

# Every variable that can put a prompt on the wire without appearing in the
# command. Collected from the routes that read them rather than retyped: the
# dry-run notice used to name the ChatGPT trio only, so a gemini run under
# `$BBM_GEMINIAPI_SYS_MSG` previewed a grouping it would not do.
PROMPT_ENV_VARS = (
    *CHATGPT_PROMPT_ENV_MAP.values(),
    *GEMINI_PROMPT_ENV_MAP.values(),
    # Deprecated; still read as a fallback by the openai family.
    "OPENAI_API_SYS_MSG",
)
