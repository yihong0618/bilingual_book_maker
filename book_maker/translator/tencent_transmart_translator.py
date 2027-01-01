import time
import uuid
import requests

from book_maker.utils import TO_LANGUAGE_CODE

from ..request_retry import patient_retry, raise_if_refused
from ..redaction import redact
from .base_translator import Base, NO_PROMPT_SECTIONS

# (connect, read), in seconds, for both requests a translation makes.
# `requests` waits for ever by default, and the analysis request had no
# limit at all.
TIMEOUT = (10, 30)

# The tags TranSmart's one Chinese (`zh`, Simplified) serves.
SIMPLIFIED_CHINESE = ("zh", "zh-hans", "zh-cn", "zh-sg")


def transmart_target(language):
    """The target `lang` TranSmart is asked for, from a `--language` name or tag.

    This route serves Chinese and English only. Anything else used to fall
    through to `zh`, so a French book came back in Chinese, as did
    `--language English`, whose title-cased name missed the old match; it
    is refused by name instead.
    """
    code = TO_LANGUAGE_CODE.get(language.lower(), language).lower()
    if code in SIMPLIFIED_CHINESE:
        return "zh"
    if code.split("-")[0] == "en":
        return "en"
    raise ValueError(
        f"Tencent TranSmart does not support {language}: it translates into "
        "Chinese and English"
    )


class TencentTranSmart(Base):
    """
    Tencent TranSmart translator
    """

    # Handed text and nothing else: --prompt has no slot here.
    PROMPT_SECTION_SLOTS = NO_PROMPT_SECTIONS

    # `translate` waits out its own failures (`request_retry`), so no loader
    # wraps it in a second wait.
    owns_request_retries = True

    def __init__(self, key, language, **kwargs) -> None:
        super().__init__(key, language)
        self.api_url = "https://transmart.qq.com/api/imt"
        self.header = {
            "authority": "transmart.qq.com",
            "content-type": "application/json",
            "origin": "https://transmart.qq.com",
            "referer": "https://transmart.qq.com/zh-CN/index",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
        }
        self.uuid = str(uuid.uuid4())
        self.session = requests.Session()
        self.translate_type = transmart_target(language)

    def rotate_key(self):
        pass

    def translate(self, text):
        """TranSmart's translation of `text`: an analysis, then the request.

        The shared policy owns every retry, of either request.
        """
        return self._checked_translation(
            text, self._translate_analyzed(*self.text_analysis(text))
        )

    @patient_retry()
    def _translate_analyzed(self, source_language, text_list):
        client_key = self.get_client_key()
        api_form_data = {
            "header": {
                "fn": "auto_translation",
                "client_key": client_key,
            },
            "type": "plain",
            "model_category": "normal",
            "source": {
                "lang": source_language,
                "text_list": [""] + text_list + [""],
            },
            "target": {"lang": self.translate_type},
        }

        response = self.session.post(
            self.api_url, json=api_form_data, headers=self.header, timeout=TIMEOUT
        )
        self._check(response)
        t_text = "".join(response.json().get("auto_translation") or [])
        if not t_text.strip():
            raise ValueError(
                f"TranSmart's reply carries no translation: {redact(response.text)[:200]}"
            )
        return t_text

    @staticmethod
    def _check(response):
        """Raise for a failed answer: a refusal stops, the rest is waited."""
        raise_if_refused("TranSmart", response.status_code, response.text)
        response.raise_for_status()

    @patient_retry()
    def text_analysis(self, text):
        client_key = self.get_client_key()
        self.header.update({"Cookie": f"TSMT_CLIENT_KEY={client_key}"})
        analysis_request_data = {
            "header": {
                "fn": "text_analysis",
                "session": "",
                "client_key": client_key,
                "user": "",
            },
            "text": text,
            "type": "plain",
            "normalize": {"merge_broken_line": "false"},
        }
        r = self.session.post(
            self.api_url,
            json=analysis_request_data,
            headers=self.header,
            timeout=TIMEOUT,
        )
        # It used to return the bare text here, which `translate` could not
        # unpack into a language and a list.
        self._check(r)
        response_json_data = r.json()
        text_list = [item["tgt_str"] for item in response_json_data["sentence_list"]]
        language = response_json_data["language"]
        return language, text_list

    def get_client_key(self):
        return f"browser-chrome-121.0.0-Windows_10-{self.uuid}-{int(time.time() * 1e3)}"
