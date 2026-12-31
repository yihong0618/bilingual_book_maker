from ..redaction import redact
from .base_translator import Base, NO_PROMPT_SECTIONS
from ..request_retry import patient_retry, raise_if_refused
import json
import requests
import time

# (connect, read), in seconds. The endpoint is the user's own and may be a
# model that takes minutes before its first byte; the read limit is the
# LLM routes' 300 seconds, so a slow answer is not cut off and asked again
# for ever.
TIMEOUT = (10, 300)


class CustomAPI(Base):
    """
    Custom API translator
    """

    # Handed text and nothing else: --prompt has no slot here.
    PROMPT_SECTION_SLOTS = NO_PROMPT_SECTIONS

    # `translate` waits out its own failures (`request_retry`), so no loader
    # wraps it in a second wait.
    owns_request_retries = True

    def __init__(
        self, key, language, api_base=None, source_lang="auto", **kwargs
    ) -> None:
        super().__init__(key, language)
        # The endpoint is the whole configuration here, so it arrives as
        # --api_base like every other route. `key` used to carry the URL
        # (via the removed --custom_api) and is still accepted as a fallback.
        self.custom_api = api_base or key
        if not self.custom_api:
            raise ValueError(
                "the customapi format needs the endpoint URL: "
                "--api_format customapi --api_base https://your.host/translate"
            )
        self.language = language
        self.source_lang = source_lang

    def rotate_key(self):
        pass

    def translate(self, text):
        t_text = self._request(text)
        time.sleep(5)
        return self._checked_translation(text, t_text)

    @patient_retry()
    def _request(self, text):
        """One request for `text`; the shared policy decides about the next."""
        data = {
            "text": text,
            "source_lang": self.source_lang,
            "target_lang": self.language,
        }
        post_data = json.dumps(data)
        r = requests.post(url=self.custom_api, data=post_data, timeout=TIMEOUT)
        raise_if_refused("customapi", r.status_code, r.text)
        r.raise_for_status()
        t_text = json.loads(r.text).get("data")
        if not isinstance(t_text, str) or not t_text.strip():
            raise ValueError(
                f"the endpoint's reply carries no translation: {redact(r.text)[:200]}"
            )
        return t_text
