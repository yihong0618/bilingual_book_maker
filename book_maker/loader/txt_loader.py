import sys
from pathlib import Path

from tqdm import tqdm

from book_maker.session_context import after_checkpoint
from book_maker.files import sha256_bytes
from book_maker.utils import prompt_config_to_kwargs

from .base_loader import BaseBookLoader
from book_maker.redaction import redact
from book_maker.request_retry import refused_by_provider

from .plain_progress import (
    checkpoint_paths,
    usable_text,
    translate_text,
    read_progress,
    resume_available,
    settings,
    write_progress,
)


class TXTBookLoader(BaseBookLoader):
    # Set by the CLI from --quiet: no progress bar.
    quiet = False

    def __init__(
        self,
        txt_name,
        model,
        key,
        resume,
        language,
        model_api_base=None,
        is_test=False,
        test_num=5,
        prompt_config=None,
        single_translate=False,
        context_flag=False,
        context_paragraph_limit=0,
        temperature=1.0,
        source_lang="auto",
        parallel_workers=1,
    ) -> None:
        self.txt_name = txt_name
        self._prompt_config = prompt_config
        self.language = language
        self.translate_model = model(
            key,
            language,
            api_base=model_api_base,
            temperature=temperature,
            source_lang=source_lang,
            **prompt_config_to_kwargs(prompt_config),
        )
        self.is_test = is_test
        self.p_to_save = []
        self.bilingual_result = []
        self.bilingual_temp_result = []
        self.test_num = test_num
        self.batch_size = 10
        self.single_translate = single_translate
        self.parallel_workers = max(1, parallel_workers)

        try:
            raw = Path(txt_name).read_bytes()
            self._source_sha256 = sha256_bytes(raw)
            self.origin_book = raw.decode("utf-8").splitlines()

        except Exception as e:
            raise Exception("can not load file") from e

        self.resume = resume
        self.bin_path, self.resume_path = checkpoint_paths(
            txt_name, test_num if is_test else None
        )

    @staticmethod
    def _is_special_text(text):
        return not text.strip() or text.strip().isdigit()

    def _make_new_book(self, book):
        pass

    def make_bilingual_book(self):
        self._binding = settings(
            self._source_sha256,
            self.language,
            self._resolved_prompt(),
            line_groups=True,
            batch_size=self.batch_size,
            sample_lines=self.test_num if self.is_test else None,
        )
        if self.resume and resume_available(self.resume_path, self.txt_name):
            with read_progress(self.resume_path) as state:
                saved = state["paragraph_batches"]
                if (
                    state["text_settings"] != self._binding
                    or not isinstance(saved, list)
                    or len(saved)
                    > sum(not special for special, _ in self._source_groups())
                    or not all(usable_text(item) for item in saved)
                ):
                    raise ValueError
                self.p_to_save = saved
        try:
            with tqdm(
                total=sum(not special for special, _ in self._source_groups()),
                initial=len(self.p_to_save),
                unit="batch",
                leave=not self.is_test,
                disable=self.quiet,
            ) as pbar:
                self.bilingual_result = self._render_bilingual_result(
                    translate_missing=True, pbar=pbar
                )

            out_path = (
                f"{Path(self.txt_name).parent}/"
                f"{Path(self.txt_name).stem}_bilingual.txt"
            )
            self.save_file(out_path, self.bilingual_result)
            self.announce_saved_book(out_path)

        except KeyboardInterrupt:
            print("Interrupted. Saving progress so you can resume later.")
            print("you can resume it next time")
            self._save_progress()
            self._save_temp_book()
            sys.exit(130)
        except Exception as e:
            if not refused_by_provider(e):
                print(redact(e))
                print("you can resume it next time")
            self._save_progress()
            self._save_temp_book()
            raise

    def _source_groups(self):
        lines = self.origin_book[: self.test_num] if self.is_test else self.origin_book
        for start in range(0, len(lines), self.batch_size):
            group = lines[start : start + self.batch_size]
            yield all(self._is_special_text(line) for line in group), "\n".join(group)

    def _render_bilingual_result(self, translate_missing, pbar=None):
        result = []
        batch_index = 0
        for special, batch_text in self._source_groups():
            if special:
                result.append(batch_text)
                continue
            if batch_index < len(self.p_to_save):
                translated_text = self.p_to_save[batch_index]
            elif translate_missing:
                try:
                    translated_text = translate_text(self.translate_model, batch_text)
                except Exception as e:
                    if refused_by_provider(e):
                        raise
                    # Not `print`: that would land on the progress bar's line.
                    tqdm.write(redact(e))
                    raise Exception("Something is wrong when translate") from e
                self.p_to_save.append(translated_text)
                self._save_progress()
                if pbar is not None:
                    pbar.update(1)
                after_checkpoint()
            else:
                translated_text = None

            if not self.single_translate:
                result.append(batch_text)
            if translated_text is not None:
                result.append(translated_text)

            batch_index += 1

        return result

    def _save_temp_book(self):
        self.bilingual_temp_result = self._render_bilingual_result(
            translate_missing=False
        )

        self.save_file(
            f"{Path(self.txt_name).parent}/{Path(self.txt_name).stem}_bilingual_temp.txt",
            self.bilingual_temp_result,
        )

    def _save_progress(self):
        write_progress(
            self.bin_path,
            {"text_settings": self._binding, "paragraph_batches": self.p_to_save},
            sample_fields=(
                ("text_settings", "paragraph_batches") if self.is_test else None
            ),
        )
