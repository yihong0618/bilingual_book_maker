import json

import requests

from ..request_retry import patient_retry, raise_if_refused
from .base_translator import Base, NO_PROMPT_SECTIONS

# (connect, read), in seconds. `requests` waits for ever by default, and a
# connection that stops answering must end its attempt so the next can start.
TIMEOUT = (10, 60)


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
        # caiyun api only supports: zh2en, zh2ja, en2zh, ja2zh
        self.translate_type = "auto2zh"
        if self.language == "english":
            self.translate_type = "auto2en"
        elif self.language == "japanese":
            self.translate_type = "auto2ja"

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
            timeout=TIMEOUT,
        )
        raise_if_refused("Caiyun", response.status_code, response.text)
        response.raise_for_status()
        t_text = response.json().get("target")
        if not isinstance(t_text, str) or not t_text:
            raise ValueError(
                f"Caiyun's reply carries no translation: {response.text[:200]}"
            )

        # for issue #279
        if num:
            t_text = str(num) + "\n" + t_text
        return t_text
