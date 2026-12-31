import json

import requests
from .destination import check_redirect

from book_maker.utils import TO_LANGUAGE_CODE

from ..request_retry import patient_retry, raise_if_refused
from ..redaction import redact
from .base_translator import Base, NO_PROMPT_SECTIONS

# (connect, read), in seconds. `requests` waits for ever by default, and a
# connection that stops answering must end its attempt so the next can start.
TIMEOUT = (10, 60)

# DeepL's own target codes, which are not the tags the shared table stamps
# books with: it has one `zh`, and its regional codes are cased its way. The
# table stays correct BCP-47; the spelling DeepL is asked for is made here.
# Anything not listed reaches the allowlist below as the table has it, and
# an unsupported language is refused there by name.
DEEPL_TARGETS = {
    "zh-hans": "zh",
    "zh-cn": "zh",
    "zh-sg": "zh",
    "en-us": "en-US",
    "en-gb": "en-GB",
    "pt-pt": "pt-PT",
    "pt-br": "pt-BR",
    "no": "nb",
}


def deepl_target(language):
    """The `target` DeepL is asked for, from a `--language` name or tag."""
    code = TO_LANGUAGE_CODE.get(language.lower(), language)
    return DEEPL_TARGETS.get(code.lower(), code)


# Every target DeepL serves. Both routes ask the same engine, so one list.
DEEPL_SUPPORTED = (
    "bg",
    "zh",
    "cs",
    "da",
    "nl",
    "en-US",
    "en-GB",
    "et",
    "fi",
    "fr",
    "de",
    "el",
    "hu",
    "id",
    "it",
    "ja",
    "lv",
    "lt",
    "pl",
    "pt-PT",
    "pt-BR",
    "ro",
    "ru",
    "sk",
    "sl",
    "es",
    "sv",
    "tr",
    "uk",
    "ko",
    "nb",
)


def deepl_source(language):
    source = (language or "auto").strip().lower()
    if source == "auto":
        return "auto"
    return deepl_target(source).split("-")[0].upper()


def deepl_supported_target(language):
    """`deepl_target`, refusing by name what DeepL does not translate into."""
    l = deepl_target(language)
    if l not in DEEPL_SUPPORTED:
        raise Exception(f"DeepL do not support {l}")
    return l


class DeepL(Base):
    """
    DeepL translator
    """

    # Handed text and nothing else: --prompt has no slot here.
    PROMPT_SECTION_SLOTS = NO_PROMPT_SECTIONS

    # `translate` waits out its own failures (`request_retry`), so no loader
    # wraps it in a second wait.
    owns_request_retries = True

    def __init__(self, key, language, source_lang="auto", **kwargs) -> None:
        super().__init__(key, language)
        self.api_url = "https://dpl-translator.p.rapidapi.com/translate"
        self.headers = {
            "content-type": "application/json",
            "X-RapidAPI-Key": "",
            "X-RapidAPI-Host": "dpl-translator.p.rapidapi.com",
        }
        self.language = deepl_supported_target(language)
        self.source_lang = deepl_source(source_lang)

    def rotate_key(self):
        self.headers["X-RapidAPI-Key"] = f"{next(self.keys)}"

    @patient_retry()
    def translate(self, text):
        """DeepL's translation of `text`; the shared policy owns every retry."""
        self.rotate_key()
        payload = {"text": text, "source": self.source_lang, "target": self.language}
        response = requests.request(
            "POST",
            self.api_url,
            data=json.dumps(payload),
            headers=self.headers,
            hooks={"response": check_redirect},
            timeout=TIMEOUT,
        )
        raise_if_refused("DeepL", response.status_code, response.text)
        response.raise_for_status()
        t_text = response.json().get("text")
        if not isinstance(t_text, str) or not t_text.strip():
            raise ValueError(
                f"DeepL's reply carries no translation: {redact(response.text)[:200]}"
            )
        return self._checked_translation(text, t_text)
