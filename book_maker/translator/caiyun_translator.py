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

# The tags Caiyun's one Chinese (`zh`, Simplified) serves.
SIMPLIFIED_CHINESE = ("zh", "zh-hans", "zh-cn", "zh-sg")


def caiyun_trans_type(language):
    """The `trans_type` Caiyun is asked for, from a `--language` name or tag.

    Caiyun translates into Simplified Chinese, English and Japanese only.
    Anything else used to fall through to `auto2zh`, so a French book came
    back in Chinese, as did `--language English`, whose title-cased name
    missed the old match; it is refused by name instead.
    """
    code = TO_LANGUAGE_CODE.get(language.lower(), language).lower()
    if code in SIMPLIFIED_CHINESE:
        return "auto2zh"
    if code.split("-")[0] == "en":
        return "auto2en"
    if code.split("-")[0] == "ja":
        return "auto2ja"
    raise ValueError(
        f"Caiyun does not support {language}: it translates into "
        "Simplified Chinese, English and Japanese"
    )


class Caiyun(Base):
    """
    caiyun translator
    """

    # Handed text and nothing else: --prompt has no slot here.
    PROMPT_SECTION_SLOTS = NO_PROMPT_SECTIONS

    # `translate` waits out its own failures (`request_retry`), so no loader
    # wraps it in a second wait.
    owns_request_retries = True

    def __init__(self, key, language, **kwargs) -> None:
        super().__init__(key, language)
        self.api_url = "https://api.interpreter.caiyunai.com/v1/translator"
        self.headers = {
            "content-type": "application/json",
            # One key per request, set by rotate_key: `key` may be the whole
            # comma-separated list, which is not a credential.
            "x-authorization": f"token {next(self.keys)}",
        }
        self.translate_type = caiyun_trans_type(language)

    def rotate_key(self):
        self.headers["x-authorization"] = f"token {next(self.keys)}"

    @patient_retry()
    def translate(self, text):
        """Caiyun's translation of `text`; the shared policy owns every retry.

        A reply without `target` — the service's rate-limit answer among
        them — is asked again under the policy's waits; it used to get one
        blind retry after 60 seconds.
        """
        self.rotate_key()
        # for caiyun translate src issue #279
        text_list = text.splitlines()
        num = None
        if len(text_list) > 1:
            if text_list[0].isdigit():
                num = text_list[0]
        payload = {
            "source": text,
            "trans_type": self.translate_type,
            "request_id": "demo",
            "detect": True,
        }
        response = requests.request(
            "POST",
            self.api_url,
            data=json.dumps(payload),
            headers=self.headers,
            hooks={"response": check_redirect},
            timeout=TIMEOUT,
        )
        raise_if_refused("Caiyun", response.status_code, response.text)
        response.raise_for_status()
        t_text = response.json().get("target")
        if not isinstance(t_text, str) or not t_text.strip():
            raise ValueError(
                f"Caiyun's reply carries no translation: {redact(response.text)[:200]}"
            )

        # for issue #279
        if num and t_text.splitlines()[0].strip() != num:
            t_text = str(num) + "\n" + t_text
        return self._checked_translation(text, t_text)
