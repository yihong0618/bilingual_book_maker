"""
inspired by: https://github.com/jesselau76/srt-gpt-translator, MIT License
"""

import codecs
import re
import sys
from pathlib import Path

from tqdm import tqdm

from book_maker.session_context import after_checkpoint
from book_maker.files import sha256_bytes
from book_maker.request_retry import request_attempts
from book_maker.utils import prompt_config_to_kwargs

from .base_loader import BaseBookLoader
from book_maker.redaction import redact
from book_maker.request_retry import refused_by_provider

from .plain_progress import (
    checkpoint_paths,
    usable_text,
    read_progress,
    resume_available,
    settings,
    write_progress,
)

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


EMPTY_CUE = "The reply for subtitle {number} contained no text."
RETRY_CUES_SEPARATELY = "retry it one by one:  {first} - {last}"


STAMP = r"\d+:\d{2}:\d{2}[.,]\d{3}"
TIMELINE = re.compile(rf"{STAMP}\s*-->\s*{STAMP}(?:\s+.*)?")


class SRTBookLoader(BaseBookLoader):
    # An srt block is separated from the next by a blank line.
    SAVE_FILE_SEPARATOR = "\n\n"
    # Set by the CLI from --quiet: no progress bar.
    quiet = False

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
        self._prompt_config = {**DEFAULT_PROMPT_CONFIG, **(prompt_config or {})}
        self.language = language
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
            **prompt_config_to_kwargs(self._prompt_config),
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
        self.bin_path, self.resume_path = checkpoint_paths(
            srt_name, test_num if is_test else None
        )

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
            if (
                len(lines) < 2
                or not lines[0].strip().isdigit()
                or not TIMELINE.fullmatch(lines[1].strip())
            ):
                raise SystemExit(
                    f"{self.srt_name}: invalid number or timeline in cue {len(final_blocks)+1}"
                )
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
        self.bilingual_result.append(f"{head}\n{text}" if text else head.rstrip())

    def _get_block_translate(self, block):
        return f"{block['number']}\n{block['text']}"

    @staticmethod
    def _dialogue(text, cue):
        """Reject bare cue headers, including those in older checkpoints."""
        if not usable_text(text):
            return None
        text = text.strip()
        if text == cue["number"] and not cue["text"].isdigit():
            return None
        if any(
            TIMELINE.fullmatch(line.strip()) for line in text.splitlines()
        ) or re.search(r"\n\s*\n\s*\d+\s*\n", text):
            return None
        return re.sub(r"\n\s*\n", "\n", text)

    @staticmethod
    def _aligned_reply(reply, cues):
        if len(cues) == 1:
            cue = cues[0]
            lines = (reply or "").strip().lstrip("\ufeff").splitlines()
            # Some adapters restore an already echoed number. Do not
            # mistake number-only dialogue for an empty header.
            if len(lines) > 1 and lines[0].strip().isdigit():
                if lines[0].strip() != cue["number"]:
                    return None
                lines.pop(0)
                if (
                    len(lines) > 1
                    and lines[0].strip() == cue["number"]
                    and not cue["text"].startswith(cue["number"] + "\n")
                ):
                    lines.pop(0)
            if lines and lines[0].strip() == cue["time"]:
                lines.pop(0)
            text = SRTBookLoader._dialogue("\n".join(lines), cue)
            return [text] if text else None

        parts = re.split(r"\n\s*\n", (reply or "").strip())
        if len(parts) != len(cues):
            return None
        texts = []
        for part, cue in zip(parts, cues):
            lines = part.strip().splitlines()
            if len(lines) < 2 or lines[0].strip() != cue["number"]:
                return None
            single = SRTBookLoader._aligned_reply(part, [cue])
            if single is None:
                return None
            texts.extend(single)
        return texts

    def _translate_cues(self, cues):
        if len(cues) > 1:
            source = "\n\n".join(self._get_block_translate(cue) for cue in cues)
            aligned = self._aligned_reply(self.translate_model.translate(source), cues)
            if aligned is not None:
                yield aligned
                after_checkpoint()
                return
            # Not `print`: that would land on the progress bar's line.
            tqdm.write(
                RETRY_CUES_SEPARATELY.format(
                    first=cues[0]["number"], last=cues[-1]["number"]
                )
            )
        for cue in cues:
            if not cue["text"]:
                yield [""]
                continue
            for attempt in request_attempts():
                reply = self.translate_model.translate(self._get_block_translate(cue))
                with attempt:
                    aligned = self._aligned_reply(reply, [cue])
                    if aligned is None:
                        raise ValueError(EMPTY_CUE.format(number=cue["number"]))
                if aligned is not None:
                    yield aligned
                    after_checkpoint()
                    break

    def _cue_groups(self):
        begin = size = 0
        for index, cue in enumerate(self.blocks):
            if not cue["text"]:
                if size:
                    yield begin, index
                yield index, index + 1
                begin, size = index + 1, 0
                continue
            length = len(self._get_block_translate(cue))
            if size and size + 2 + length > self.accumulated_num:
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
            raw = Path(self.srt_name).read_bytes()
            self.output_encoding = (
                "utf-8-sig" if raw.startswith(codecs.BOM_UTF8) else "utf-8"
            )
            self.blocks = self._parse_srt(
                raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
            )
        except Exception as e:
            raise Exception("can not load file") from e

        self._binding = settings(
            sha256_bytes(raw),
            self.language,
            self._resolved_prompt(),
            accumulated_num=self.accumulated_num,
        )
        if self.resume and resume_available(self.resume_path, self.srt_name):
            with read_progress(self.resume_path) as state:
                cues = state["cues"]
                if (
                    state["subtitle_settings"] != self._binding
                    or not isinstance(cues, list)
                    or len(cues) > len(self.blocks)
                ):
                    raise ValueError
                saved = []
                for cue, source in zip(cues, self.blocks):
                    if cue["number"] != source["number"]:
                        raise ValueError
                    if not source["text"] and cue["text"] == "":
                        saved.append("")
                        continue
                    text = self._dialogue(cue["text"], source)
                    if not source["text"] or text is None:
                        raise ValueError
                    saved.append(text)
                self.p_to_save = saved

        try:
            total = len(self.blocks)
            if self.is_test:
                total = min(total, self.test_num)
            with tqdm(
                total=total,
                # A checkpoint may hold more cues than a `--test` run covers.
                initial=min(len(self.p_to_save), total),
                unit="cue",
                leave=not self.is_test,
                disable=self.quiet,
            ) as pbar:
                for begin, end in self._cue_groups():
                    end = min(end, total)
                    missing = max(begin, len(self.p_to_save))
                    for texts in self._translate_cues(self.blocks[missing:end]):
                        self.p_to_save.extend(texts)
                        self._save_progress()
                        pbar.update(len(texts))
                    for index in range(begin, end):
                        self._emit_block(index, self.p_to_save[index])
                    if end == total:
                        break

            out_path = (
                f"{Path(self.srt_name).parent}/"
                f"{Path(self.srt_name).stem}_bilingual.srt"
            )
            self.save_file(out_path, self.bilingual_result)
            self.announce_saved_book(out_path)

        except (KeyboardInterrupt, Exception) as e:
            self._save_progress()
            self._save_temp_book()
            if refused_by_provider(e):
                raise
            print(redact(e))
            print("you can resume it next time")
            sys.exit(130 if isinstance(e, KeyboardInterrupt) else 1)

    def _save_temp_book(self):
        for i, block in enumerate(self.blocks):
            if not block["text"]:
                self.bilingual_temp_result.append(self._get_block_except_text(block))
            elif i < len(self.p_to_save):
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
        cues = [
            {"number": source["number"], "text": text}
            for source, text in zip(self.blocks, self.p_to_save)
        ]
        write_progress(
            self.bin_path,
            {"subtitle_settings": self._binding, "cues": cues},
            sample_fields=("subtitle_settings", "cues") if self.is_test else None,
        )
