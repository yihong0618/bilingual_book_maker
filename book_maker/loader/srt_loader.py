"""
inspired by: https://github.com/jesselau76/srt-gpt-translator, MIT License
"""

import re
import sys
from pathlib import Path

from book_maker.request_retry import request_attempts
from book_maker.utils import prompt_config_to_kwargs

from .base_loader import BaseBookLoader

# This loader's own default prompt, and the reason it has one: a subtitle
# block is a number, a timeline and the line, and a model told only
# "translate this" rewrites all three. It is a *default* — `--prompt` sits on
# top of it section by section, the way every other loader's default gives
# way. An operator replacing the `user` template takes the timeline
# instruction with it, which is what the CLI's C4 row says out loud.
DEFAULT_PROMPT_CONFIG = {
    "system": "You are a srt subtitle file translator.",
    "user": (
        "Translate the following subtitle text into {language}, but keep the "
        "subtitle number and timeline and newlines unchanged: \n{text}"
    ),
}


MISALIGNED_CUE = "The reply did not match subtitle {number}."
RETRY_CUES_SEPARATELY = "retry it one by one:  {first} - {last}"


class SRTBookLoader(BaseBookLoader):
    # An srt block is separated from the next by a blank line.
    SAVE_FILE_SEPARATOR = "\n\n"

    def __init__(
        self,
        srt_name,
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
        self.srt_name = srt_name
        self.translate_model = model(
            key,
            language,
            api_base=model_api_base,
            temperature=temperature,
            source_lang=source_lang,
            # The operator's sections over this loader's own, one by one: a
            # `--prompt` carrying only a `user` template keeps the subtitle
            # system message rather than silently losing it. The whole config
            # used to be discarded here, so `--prompt` was accepted and did
            # nothing on srt books.
            **prompt_config_to_kwargs(
                {**DEFAULT_PROMPT_CONFIG, **(prompt_config or {})}
            ),
        )
        self.is_test = is_test
        self.p_to_save = []
        self.bilingual_result = []
        self.bilingual_temp_result = []
        self.test_num = test_num
        self.accumulated_num = 1
        self.blocks = []
        self.single_translate = single_translate
        self.parallel_workers = max(1, parallel_workers)

        self.resume = resume
        self.bin_path = f"{Path(srt_name).parent}/.{Path(srt_name).stem}.temp.bin"
        if self.resume:
            self.load_state()

    def _make_new_book(self, book):
        pass

    def _parse_srt(self, srt_text):
        blocks = re.split(r"\n\s*\n", srt_text)

        final_blocks = []
        new_block = {}
        for block in blocks:
            if block.strip() == "":
                continue

            lines = block.strip().splitlines()
            new_block["number"] = lines[0].strip()
            timestamp = lines[1].strip()
            new_block["time"] = timestamp
            text = "\n".join(lines[2:]).strip()
            new_block["text"] = text
            final_blocks.append(new_block)
            new_block = {}

        return final_blocks

    def _get_block_text(self, block):
        return f"{block['number']}\n{block['time']}\n{block['text']}"

    def _get_block_except_text(self, block):
        return f"{block['number']}\n{block['time']}"

    def _emit_block(self, position, text):
        """Append one output block: the source block's head, then `text`.

        `--single_translate` drops the source line and keeps the number and
        the timestamp, which are what makes the file still an srt.
        """
        head = (
            self._get_block_except_text(self.blocks[position])
            if self.single_translate
            else self._get_block_text(self.blocks[position])
        )
        self.bilingual_result.append(f"{head}\n{text}")

    def _get_block_translate(self, block):
        return f"{block['number']}\n{block['text']}"

    @staticmethod
    def _aligned_reply(reply, cues):
        parts = re.split(r"\n\s*\n", (reply or "").strip())
        if len(parts) != len(cues):
            return None
        texts = []
        for part, cue in zip(parts, cues):
            lines = part.strip().splitlines()
            if len(lines) >= 2 and lines[0].strip().isdigit():
                if lines.pop(0).strip() != cue["number"]:
                    return None
                if lines and "-->" in lines[0]:
                    lines.pop(0)
            elif len(cues) != 1:
                return None
            text = "\n".join(lines).strip()
            if not text:
                return None
            texts.append(text)
        return texts

    def _translate_cues(self, cues):
        if len(cues) > 1:
            source = "\n\n".join(self._get_block_translate(cue) for cue in cues)
            aligned = self._aligned_reply(self.translate_model.translate(source), cues)
            if aligned is not None:
                yield from aligned
                return
            print(
                RETRY_CUES_SEPARATELY.format(
                    first=cues[0]["number"], last=cues[-1]["number"]
                )
            )
        for cue in cues:
            for attempt in request_attempts():
                reply = self.translate_model.translate(self._get_block_translate(cue))
                with attempt:
                    aligned = self._aligned_reply(reply, [cue])
                    if aligned is None:
                        raise ValueError(MISALIGNED_CUE.format(number=cue["number"]))
                if aligned is not None:
                    yield aligned[0]
                    break

    def _cue_groups(self):
        begin = size = 0
        for index, cue in enumerate(self.blocks):
            length = len(self._get_block_translate(cue))
            if size and size + length >= self.accumulated_num:
                yield begin, index
                begin, size = index, 0
            size += (2 if size else 0) + length
        if size:
            yield begin, len(self.blocks)

    def make_bilingual_book(self):
        if self.accumulated_num > 512:
            print(f"{self.accumulated_num} is too large, shrink it to 512.")
            self.accumulated_num = 512

        try:
            with open(f"{self.srt_name}", encoding="utf-8") as f:
                self.blocks = self._parse_srt(f.read())
        except Exception as e:
            raise Exception("can not load file") from e

        try:
            for begin, end in self._cue_groups():
                missing = max(begin, len(self.p_to_save))
                for text in self._translate_cues(self.blocks[missing:end]):
                    self.p_to_save.append(text)
                for index in range(begin, end):
                    self._emit_block(index, self.p_to_save[index])
                if self.is_test and end > self.test_num:
                    break

            out_path = (
                f"{Path(self.srt_name).parent}/"
                f"{Path(self.srt_name).stem}_bilingual.srt"
            )
            self.save_file(out_path, self.bilingual_result)
            self.announce_saved_book(out_path)

        except (KeyboardInterrupt, Exception) as e:
            print(e)
            print("you can resume it next time")
            self._save_progress()
            self._save_temp_book()
            sys.exit(130 if isinstance(e, KeyboardInterrupt) else 1)

    def _save_temp_book(self):
        for i, block in enumerate(self.blocks):
            if i < len(self.p_to_save):
                text = self.p_to_save[i]
                self.bilingual_temp_result.append(
                    f"{self._get_block_text(block)}\n{text}"
                )
            else:
                self.bilingual_temp_result.append(f"{self._get_block_text(block)}\n")

        self.save_file(
            f"{Path(self.srt_name).parent}/{Path(self.srt_name).stem}_bilingual_temp.srt",
            self.bilingual_temp_result,
        )

    def _save_progress(self):
        try:
            with open(self.bin_path, "w", encoding="utf-8") as f:
                f.write("===".join(self.p_to_save))
        except Exception as e:
            raise Exception("can not save resume file") from e

    def load_state(self):
        try:
            with open(self.bin_path, encoding="utf-8") as f:
                text = f.read()
                if text:
                    self.p_to_save = text.split("===")
                else:
                    self.p_to_save = []

        except Exception as e:
            raise Exception("can not load resume file") from e
