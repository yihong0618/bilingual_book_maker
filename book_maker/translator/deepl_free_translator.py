import time
import random

from ..request_retry import patient_retry
from ..vendor import deeplx
from .base_translator import Base, NO_PROMPT_SECTIONS
from .deepl_translator import deepl_source, deepl_supported_target


class DeepLFree(Base):
    """
    DeepL free translator
    """

    # Handed text and nothing else: --prompt has no slot here.
    PROMPT_SECTION_SLOTS = NO_PROMPT_SECTIONS

    # `translate` waits out its own failures (`request_retry`), so no loader
    # wraps it in a second wait.
    owns_request_retries = True

    def __init__(self, key, language, source_lang="auto", **kwargs) -> None:
        super().__init__(key, language)
        self.language = deepl_supported_target(language)
        self.source_lang = deepl_source(source_lang)
        self.time_random = [0.3, 0.5, 1, 1.3, 1.5, 2]

    def rotate_key(self):
        pass

    def translate(self, text):
        t_text = self._request(text)
        # spider rule
        time.sleep(random.choice(self.time_random))
        return self._checked_translation(text, t_text)

    @patient_retry()
    def _request(self, text):
        """One request for `text`; the shared policy decides about the next."""
        t_text = deeplx.translate(text, self.source_lang, self.language)
        if not isinstance(t_text, str) or not t_text.strip():
            raise ValueError("DeepL free answered with no translation")
        return t_text
