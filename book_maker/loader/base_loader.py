import json
import os
from abc import ABC, abstractmethod

from book_maker.files import replacement_for


class BaseBookLoader(ABC):
    # Raised to True on the instance by `announce_saved_book`. A class
    # attribute so no loader needs an __init__ of its own to own the flag.
    _announced_saved_book = False

    # What `save_file` joins its content lines with. The text writers all
    # join with a newline; srt separates its blocks with a blank line.
    SAVE_FILE_SEPARATOR = "\n"
    output_encoding = "utf-8"

    @staticmethod
    def _is_special_text(text):
        return text.isdigit() or text.isspace()

    def save_file(self, book_path, content):
        try:
            with open(book_path, "w", encoding=self.output_encoding) as f:
                f.write(self.SAVE_FILE_SEPARATOR.join(content))
        except Exception as e:
            raise Exception("can not save file") from e

    def _publish_text(self, path):
        with replacement_for(path) as candidate:
            self.save_file(candidate, self.bilingual_result)

    def announce_saved_book(self, path):
        """The last line of a finished run: the file it produced, in full.

        Every writer below names its output relative to the source book, so
        a caller that started somewhere else — a script, an agent, a shell in
        another directory — had to reconstruct where the file landed, and a
        run that wrote nothing looked exactly like one that did. Called at
        the point the file exists, on the success path only, and at most once
        per run: several writers may write the same book (a batched epub run
        writes it twice), and one run produces one announcement.

        Builtin `print`, deliberately, not `rich.print`: rich wraps at the 80
        columns it assumes for a pipe, and a path broken across two lines is
        the one thing this line exists to hand a caller intact.
        """
        if self._announced_saved_book:
            return
        self._announced_saved_book = True
        print(f"Bilingual book saved: {os.path.abspath(path)}")

    @abstractmethod
    def _make_new_book(self, book):
        pass

    @abstractmethod
    def make_bilingual_book(self):
        pass

    def _resolved_prompt(self):
        """The prompt the run sends, not the one the command typed.

        `--prompt` is only one of the places a prompt comes from: the
        environment (`$OPENAI_API_SYS_MSG`, `$BBM_CHATGPTAPI_*_MSG`), the
        route's own default and the `--source_lang` note all settle
        into it. Hashing the raw `--prompt` config missed every one of
        them, so exporting a different system message and resuming spliced
        two sets of instructions into one book without a word.

        A route that cannot answer (a fixed MT engine, a test double built
        without the base's `__init__`) falls back to the raw config, which
        is what the fingerprint had before and still binds `--prompt`.
        """
        model = self.translate_model
        try:
            return model.resolved_prompt_parts()
        except Exception:
            return self._prompt_config or {}

    @staticmethod
    def _legacy_state(content):
        try:
            state = json.loads(content)
        except json.JSONDecodeError:
            state = content.splitlines()
        if not isinstance(state, list):
            raise ValueError("resume file must contain a list")
        return state

    @abstractmethod
    def _save_temp_book(self):
        pass
