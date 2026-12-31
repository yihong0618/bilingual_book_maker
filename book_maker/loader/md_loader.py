import json
import re
import sys
import threading
from copy import copy
from dataclasses import dataclass
from pathlib import Path
from time import monotonic

from rich import print
from rich.markup import escape
from tqdm import tqdm

from book_maker.files import replacement_for, sha256_file, sha256_text
from book_maker.loader.plain_progress import progress_path
from book_maker.session_context import after_checkpoint, handoff_due
from book_maker.request_retry import (
    check_running,
    accepting_result,
    refused_by_provider,
    run_parallel,
)
from book_maker.redaction import redact
from book_maker.session_context import handoff_path
from book_maker.translator.claude_batch import PARALLEL_SET_ASIDE, state_path_beside
from book_maker.translator.contributions import capture_models
from book_maker.utils import prompt_config_to_kwargs

from .base_loader import BaseBookLoader
from .helper import translate_list_or_singles


@dataclass(frozen=True)
class MarkdownBlock:
    text: str
    translatable: bool = True
    # 1-based line in the source file where the block starts: the block's
    # stable identity for anything reported back to the operator.
    line: int | None = None


@dataclass(frozen=True)
class MarkdownBatch:
    block_texts: list[str]
    breadcrumb: str = ""
    block_lines: tuple = ()


# The same inline picture must survive model protection and be removed
# exactly once from the translated copy of a reading edition.
INLINE_IMAGE = (
    r"!\[(?:[^\[\]\n]|\[[^\]\n]*\])*\]\((?:<[^>\n]+>|(?:[^()\n]|\([^()\n]*\))*)\)"
)


MARKDOWN_CHECKPOINT_REFUSED = (
    "Cannot resume from {path}: invalid checkpoint or different source, settings or batching. "
    "Restore the matching source, settings and checkpoint, or move the checkpoint "
    "aside and start a new translation without --resume."
)


class MarkdownCheckpointRefused(SystemExit):
    """Stop before requesting a translation or replacing the checkpoint."""


def guard_live_requests(path):
    """A collected receipt is not proof that its answers reached the book."""
    if not path.exists():
        return
    try:
        state = json.loads(path.read_bytes())
        if (
            isinstance(state, dict)
            and state.get("batches") == []
            and state.get("results") == {}
            and not state.get("submitting")
        ):
            return
    except (OSError, ValueError):
        pass
    raise MarkdownCheckpointRefused(
        f"{path} may contain paid Message Batches. Rerun with --batch-api and "
        "the original settings to collect them. If submission is uncertain, "
        "check the batch id with the provider first."
    )


class MarkdownBookLoader(BaseBookLoader):
    SAVE_FILE_SEPARATOR = "\n\n"

    # Set by the CLI from --quiet: no echo of each translated block.
    quiet = False
    _track_models = False
    CHECKPOINT_BATCHES = 16
    CHECKPOINT_SECONDS = 30
    CHECKPOINT_FORMAT = "markdown-batches-v1"

    def __init__(
        self,
        md_name,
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
        context_mode="window",
        context_compact_at=None,
        no_context_compact=False,
        glossary=None,
        glossary_auto=None,
        temperature=1.0,
        source_lang="auto",
        parallel_workers=1,
    ) -> None:
        self.md_name = md_name
        # Bundle reports already live in an isolated directory. On plain
        # Markdown keep the suffix, just as for the paid checkpoint.
        self._handoff = (
            handoff_path(md_name)
            if self._track_models
            else Path(md_name).with_name(f"{Path(md_name).name}_handoff.md")
        )
        # What --language asked for, as the translator is given it.
        self.target_language = language
        self.translate_model = model(
            key,
            language,
            api_base=model_api_base,
            temperature=temperature,
            source_lang=source_lang,
            context_flag=context_flag,
            context_paragraph_limit=context_paragraph_limit,
            context_mode=context_mode,
            context_compact_at=context_compact_at,
            no_context_compact=no_context_compact,
            glossary=glossary,
            glossary_auto=glossary_auto,
            handoff_path=self._handoff,
            **prompt_config_to_kwargs(prompt_config),
        )
        self._prompt_config = prompt_config
        self._settings = [
            language,
            source_lang,
            [vars(e) for e in glossary.entries] if glossary else [],
            glossary_auto,
        ]
        self._session_requested = context_flag and context_mode == "session"
        self._handoff_digest = None
        self._initial_report = (
            self._report_version() if self._session_requested else None
        )
        self.is_test = is_test
        self.p_to_save = []
        self.bilingual_result = []
        self.bilingual_temp_result = []
        self.test_num = test_num
        self.batch_size = 10
        self.md_chunk_char_budget = 2000
        self.single_translate = single_translate
        self.context_flag = context_flag
        self.context_paragraph_limit = context_paragraph_limit
        self.parallel_workers = max(1, parallel_workers)
        self.md_blocks = []

        try:
            with open(f"{md_name}", encoding="utf-8") as f:
                self.origin_book = f.read().splitlines()

        except Exception as e:
            raise Exception("can not load file") from e

        self.resume = resume
        self.bin_path = self._state_path(md_name)
        self._checkpoint_source = None
        self._settings_digest = None
        if self.resume:
            self.load_state()
        elif hasattr(self, "_old_path") and Path(self.bin_path).exists():
            # A double-suffix EPUB may still use this name.
            try:
                prior = json.loads(Path(self.bin_path).read_bytes())
                if (
                    not isinstance(prior, dict)
                    or prior.get("format") != self.CHECKPOINT_FORMAT
                ):
                    raise ValueError
            except (OSError, ValueError):
                raise MarkdownCheckpointRefused(
                    MARKDOWN_CHECKPOINT_REFUSED.format(path=self.bin_path)
                ) from None

        self.process_markdown_content()

    def _state_path(self, md_name):
        """Where the resume file lives. A hidden sibling of the book.

        Overridable so a caller that owns a directory layout of its own (the
        PDF/Markdown bundle harness) can put the resume file where the rest
        of its working state is, without this loader knowing about bundles.
        """
        self._old_path = Path(md_name).with_name(f".{Path(md_name).stem}.temp.bin")
        return str(progress_path(md_name))

    def _output_path(self):
        """The bilingual Markdown this run writes, named after the source."""
        return f"{Path(self.md_name).parent}/{Path(self.md_name).stem}_bilingual.md"

    def _temp_output_path(self):
        """Where an interrupted run leaves what it had translated so far."""
        return (
            f"{Path(self.md_name).parent}/"
            f"{Path(self.md_name).stem}_bilingual_temp.txt"
        )

    def load_state(self):
        path = Path(self.bin_path)
        if not path.exists() and hasattr(self, "_old_path") and self._old_path.exists():
            raise MarkdownCheckpointRefused(
                f"{self._old_path} is shared with other formats and cannot verify the language or prompt. "
                "It was kept. Run without --resume to start over."
            )
        refusal = MARKDOWN_CHECKPOINT_REFUSED.format(path=path)
        try:
            state = json.loads(path.read_bytes())
            if (
                state["format"] != self.CHECKPOINT_FORMAT
                or (not self._track_models and "settings" not in state)
                or not isinstance(state["source"], str)
                or not isinstance(state["results"], list)
            ):
                raise ValueError("invalid checkpoint")
            self._restore_checkpoint(state)
        except (OSError, ValueError, TypeError, KeyError):
            raise MarkdownCheckpointRefused(refusal) from None

    def _restore_checkpoint(self, state):
        self._checkpoint_source = state["source"]
        self.p_to_save = state["results"]
        self._saved_settings = state.get("settings")
        self._saved_report = state.get("handoff")

    def _settings_hash(self):
        return sha256_text(
            json.dumps(
                [self._settings, self._resolved_prompt()],
                sort_keys=True,
                ensure_ascii=False,
            )
        )

    def _report_version(self):
        try:
            stat = self._handoff.stat()
            return stat.st_ino, stat.st_mtime_ns
        except FileNotFoundError:
            return None

    def _restore_report(self):
        restore = getattr(self.translate_model, "restore_session_handoff", None)
        if (
            self._saved_report
            and restore
            and self._handoff.is_file()
            and self._saved_report == self._report_digest()
            and restore()
        ):
            self._handoff_digest = self._saved_report
            return
        print("No matching handoff; the resumed session starts fresh.")

    def _report_digest(self):
        return sha256_text(
            json.dumps(
                [
                    self._checkpoint_source,
                    self._settings_digest,
                    getattr(self, "_endpoint", ()),
                    sha256_file(self._handoff),
                ]
            )
        )

    def _bind_checkpoint(self, batches):
        # The CLI sets the chunk budget and batch size *after* construction.
        # Bind the actual partition, not the loader's constructor defaults.
        partition = [(b.block_lines, b.block_texts, b.breadcrumb) for b in batches]
        source = sha256_text(
            json.dumps([self.origin_book, partition], ensure_ascii=False)
        )
        if self._settings_digest is None:
            self._settings_digest = self._settings_hash()
        if self._checkpoint_source is None:
            self._saved_settings = self._settings_digest
            self.p_to_save = [None] * len(batches)
        else:
            refusal = MARKDOWN_CHECKPOINT_REFUSED.format(path=self.bin_path)
            # The bundle already binds effective settings, including for v1.3.4.
            if (
                source != self._checkpoint_source
                or len(self.p_to_save) != len(batches)
                or (
                    not self._track_models
                    and self._saved_settings != self._settings_digest
                )
            ):
                raise MarkdownCheckpointRefused(refusal)
            for saved, batch in zip(self.p_to_save, batches):
                if saved is not None and (
                    not isinstance(saved, list)
                    or len(saved) != len(batch.block_texts)
                    or not all(isinstance(item, str) and item.strip() for item in saved)
                ):
                    raise MarkdownCheckpointRefused(refusal)
        self._checkpoint_source = source

    def _checkpoint_data(self):
        return {
            "format": self.CHECKPOINT_FORMAT,
            "source": self._checkpoint_source,
            "results": self.p_to_save,
            "settings": self._settings_digest,
            "handoff": self._handoff_digest,
        }

    def _save_progress(self):
        path = Path(self.bin_path)
        state = self._checkpoint_data()
        with replacement_for(path) as candidate:
            with candidate.open("w", encoding="utf-8") as stream:
                json.dump(state, stream, ensure_ascii=False)
        return state

    def process_markdown_content(self):
        """Split Markdown into translatable prose blocks and pass-through blocks."""
        self.md_blocks = []
        lines = self.origin_book
        i = 0

        if len(lines) >= 2 and lines[0].strip() == "---":
            for end in range(1, len(lines)):
                if lines[end].strip() == "---":
                    self._append_block(lines[: end + 1], translatable=False, line=1)
                    i = end + 1
                    break

        current_paragraph = []

        def flush(end):
            # A paragraph is the run of lines just before `end`, so its first
            # line is known without tracking it separately.
            self._flush_paragraph(
                current_paragraph, line=end - len(current_paragraph) + 1
            )

        while i < len(lines):
            line = lines[i]
            stripped = line.strip()

            if self._is_fence_start(stripped):
                flush(i)
                current_paragraph = []
                start = i
                fence_lines, i = self._collect_fence(lines, i)
                self._append_block(fence_lines, translatable=False, line=start + 1)
                continue

            if self._is_table_start(lines, i):
                flush(i)
                current_paragraph = []
                start = i
                table_lines, i = self._collect_table(lines, i)
                self._append_block(table_lines, translatable=False, line=start + 1)
                continue

            if self._is_pass_through_line(stripped) or (
                self._is_thematic_break(stripped)
                and not (current_paragraph and set(stripped) == {"-"})
            ):
                flush(i)
                current_paragraph = []
                self._append_block([line], translatable=False, line=i + 1)
                i += 1
                continue

            if not line.strip():
                if current_paragraph:
                    flush(i)
                    current_paragraph = []
            elif line.strip().startswith("#"):
                if current_paragraph:
                    flush(i)
                    current_paragraph = []
                self._append_block([line], translatable=True, line=i + 1)
            else:
                current_paragraph.append(line)
            i += 1

        if current_paragraph:
            flush(i)

    def _append_block(self, lines, translatable=True, line=None):
        text = "\n".join(lines)
        block = MarkdownBlock(text=text, translatable=translatable, line=line)
        self.md_blocks.append(block)

    def _flush_paragraph(self, current_paragraph, line=None):
        if current_paragraph:
            self._append_block(current_paragraph, translatable=True, line=line)

    @staticmethod
    def _is_fence_start(stripped_line):
        return bool(re.match(r"^(`{3,}|~{3,})", stripped_line))

    def _collect_fence(self, lines, start):
        opening = lines[start].strip()
        marker = re.match(r"^(`{3,}|~{3,})", opening).group(1)
        fence_char = marker[0]
        min_len = len(marker)
        fence_lines = [lines[start]]
        i = start + 1

        while i < len(lines):
            fence_lines.append(lines[i])
            stripped = lines[i].strip()
            if re.match(rf"^{re.escape(fence_char)}{{{min_len},}}\s*$", stripped):
                i += 1
                break
            i += 1

        return fence_lines, i

    @staticmethod
    def _is_table_separator(line):
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) < 2:
            return False
        return all(re.match(r"^:?-{3,}:?$", cell or "") for cell in cells)

    def _is_table_start(self, lines, index):
        if "|" not in lines[index]:
            return False
        return index + 1 < len(lines) and self._is_table_separator(lines[index + 1])

    def _collect_table(self, lines, start):
        table_lines = [lines[start], lines[start + 1]]
        i = start + 2
        while i < len(lines) and "|" in lines[i] and lines[i].strip():
            table_lines.append(lines[i])
            i += 1
        return table_lines, i

    @staticmethod
    def _is_pass_through_line(stripped_line):
        return (
            bool(re.match(r"^\{\d+\}-+$", stripped_line))
            or bool(
                re.fullmatch(
                    INLINE_IMAGE + r"(?:\s*\{[^}]*\})?",
                    stripped_line,
                )
            )
            or bool(re.match(r"^<!--.*-->$", stripped_line))
        )

    @staticmethod
    def _is_thematic_break(stripped_line):
        # A rule has nothing to translate, and its echo inside a translation
        # div opens a YAML metadata block for Pandoc. A bare run of `-` right
        # under a paragraph line is that line's setext underline instead.
        return bool(re.fullmatch(r"([-*_])( *\1){2,} *", stripped_line))

    @staticmethod
    def _is_special_text(text):
        stripped = text.strip()
        return stripped.isdigit() or len(stripped) == 0

    def _make_new_book(self, book):
        pass

    def make_bilingual_book(self):
        try:
            self.bilingual_result = self._render_bilingual_result(
                translate_missing=True
            )

            out_path = self._output_path()
            with replacement_for(out_path) as candidate:
                self.save_file(candidate, self.bilingual_result)
            self.announce_saved_book(out_path)

        except KeyboardInterrupt:
            print("Interrupted. Saving progress so you can resume later.")
            self._save_temp_book()
            sys.exit(130)
        except Exception as e:
            if not refused_by_provider(e):
                print(f"Error: {escape(redact(e))}")
            self._save_temp_book()
            raise

    def _render_bilingual_result(self, translate_missing):
        render_items, batches = self._enumerate_render_items()
        translated_batches = self._translate_batches(batches, translate_missing)
        return self._assemble_render_items(render_items, batches, translated_batches)

    def _enumerate_render_items(self):
        render_items = []
        batches = []
        batch = []
        batch_breadcrumb = ""
        heading_stack = []
        translated_count = 0
        stop_after_batch = False

        def flush_batch():
            nonlocal batch, batch_breadcrumb, translated_count, stop_after_batch
            if not batch:
                return

            batch_texts = [block.text for block in batch]
            batch_text = "\n\n".join(batch_texts)
            if self._is_special_text(batch_text):
                batch = []
                batch_breadcrumb = ""
                return

            batch_index = len(batches)
            batches.append(
                MarkdownBatch(
                    batch_texts,
                    batch_breadcrumb,
                    tuple(block.line for block in batch),
                )
            )
            render_items.append(("batch", batch_index))

            translated_count += len(batch)
            batch = []
            batch_breadcrumb = ""
            if self.is_test and translated_count >= self.test_num:
                stop_after_batch = True

        for block in self.md_blocks:
            if stop_after_batch:
                break

            if not block.translatable or self._is_special_text(block.text):
                flush_batch()
                render_items.append(("text", block.text))
                continue

            if self.is_test and translated_count + len(batch) >= self.test_num:
                flush_batch()
                if stop_after_batch:
                    break

            if self._is_heading(block.text):
                flush_batch()
                heading_stack = self._update_heading_stack(heading_stack, block.text)
            elif self._would_exceed_chunk_budget(batch, block):
                flush_batch()

            if not batch:
                batch_breadcrumb = self._breadcrumb(heading_stack)

            batch.append(block)
            remaining = self.test_num - translated_count if self.is_test else None
            target_size = (
                min(self.batch_size, remaining) if remaining else self.batch_size
            )
            full = (
                len(batch) >= target_size
                or self._batch_char_count(batch) >= self.md_chunk_char_budget
            )
            if full and not self._batch_is_heading_only(batch):
                flush_batch()

        if not stop_after_batch:
            flush_batch()

        return render_items, batches

    def _translate_batches(self, batches, translate_missing):
        self._bind_checkpoint(batches)
        if not translate_missing:
            return self.p_to_save

        pending = [
            (index, batch)
            for index, batch in enumerate(batches)
            if self.p_to_save[index] is None
        ]
        if pending:
            if getattr(self.translate_model, "batch_queue", None) is None:
                guard_live_requests(state_path_beside(self.bin_path))
            if (
                hasattr(self, "_old_path")
                and not state_path_beside(self.bin_path).exists()
            ):
                old = state_path_beside(self._old_path)
                if old.exists():
                    raise MarkdownCheckpointRefused(
                        f"{old} may hold paid batches. If it belongs to this Markdown book, "
                        f"copy it to {state_path_beside(self.bin_path)} and rerun with --batch-api "
                        "to collect them. Otherwise use a separate directory."
                    )
            if self.resume and self._session_requested:
                self._restore_report()
        try:
            if pending:
                self._translate_pending(batches, pending)
        finally:
            # The stop signal has closed acceptance. In-flight replies can
            # no longer change the slots in this snapshot.
            self._save_progress()
        return self.p_to_save

    def _translate_pending(self, batches, pending):
        batched = getattr(self.translate_model, "batch_queue", None) is not None
        if batched:
            self._run_message_batch(pending)
        # A batch replay answers from stored results on one thread: the shared
        # translator swaps its prompt per request, and a worker entering
        # mid-swap would build a body the batch never saw and pay for it live.
        workers = 1 if batched else self.parallel_workers
        if batched and self.parallel_workers > 1:
            print(PARALLEL_SET_ASIDE)

        pbar = tqdm(
            total=len(batches),
            initial=len(batches) - len(pending),
            unit="batch",
            leave=not self.is_test,
            disable=self.quiet,
        )
        report_lock = threading.Lock()
        unsaved = 0
        last_save = monotonic()

        def translate_entry(index, batch, translator=None):
            nonlocal unsaved, last_save
            check_running()
            model = translator if translator is not None else self.translate_model
            with capture_models(self._track_models) as names:
                translated = self._translate_batch(
                    batch.block_texts, batch.breadcrumb, translator=model
                )
            # Accept on the worker, not in future-iteration order. One lock
            # keeps snapshots consistent and reports uninterleaved.
            with report_lock, accepting_result():
                self._accept_batch(index, translated, model, names)
                unsaved += 1
                if (
                    handoff_due()
                    or unsaved >= self.CHECKPOINT_BATCHES
                    or monotonic() - last_save >= self.CHECKPOINT_SECONDS
                ):
                    self._save_progress()
                    unsaved = 0
                    last_save = monotonic()
                for source, target in zip(
                    batch.block_texts, () if self.quiet else translated
                ):
                    # escape(): Markdown text is full of [bracketed] spans
                    # that rich would otherwise eat or crash on as markup.
                    print(escape(source))
                    print(f"[bold green]{escape(target)}[/bold green]")
                    print()
                pbar.update(1)
            after_checkpoint()
            if self._session_requested:
                version = self._report_version()
                if version and version != self._initial_report:
                    self._initial_report = version
                    self._handoff_digest = self._report_digest()
                    self._save_progress()

        try:
            if self.context_flag and workers > 1:
                self._translate_sections_parallel(pending, translate_entry)
            elif self.context_flag or min(workers, len(pending)) <= 1:
                for index, batch in pending:
                    translate_entry(index, batch)
            else:
                run_parallel(lambda entry: translate_entry(*entry), pending, workers)
        finally:
            pbar.close()

    def _accept_batch(self, index, translated, model, names):
        self.p_to_save[index] = translated

    def _run_message_batch(self, pending):
        """`--batch-api`: record every pending request, then batch them.

        The collection pass walks the same `_translate_batch` the live run
        does, so each request is built exactly as it will be replayed; the
        translator records it and raises `BatchPending` instead of sending
        it (`claude_batch`). Nothing is written to the book or the resume
        state here. Once the batch has ended, the caller translates as
        usual and every recorded request is answered from the batch.
        """
        from book_maker.translator.claude_batch import BatchPending

        queue = self.translate_model.batch_queue
        queue.mode = queue.COLLECT
        for _, batch in pending:
            try:
                self._translate_batch(batch.block_texts, batch.breadcrumb)
            except BatchPending:
                continue
        print(
            f"--batch-api: {len(queue.pending)} new request(s) for "
            f"{len(pending)} untranslated batch(es)"
        )
        self.translate_model.run_batch()
        good, bad = queue.summary()
        if bad:
            print(
                f"[yellow]--batch-api: {bad} request(s) came back without a "
                f"usable translation; they are sent live now[/yellow]"
            )

    def _translate_sections_parallel(self, pending, translate_entry):
        """Translate independent Markdown sections concurrently while keeping
        per-section context intact.

        Used when both --use_context and --parallel-workers are active. Pending
        batches are grouped into heading-delimited sections; each section is
        translated sequentially (so context accumulates in reading order) on
        its own context-isolated translator clone, and sections run in
        parallel. Results are recorded by batch index, so output order is
        preserved regardless of completion order.
        """
        sections = self._group_sections(pending)
        effective_workers = min(self.parallel_workers, len(sections))

        if effective_workers <= 1:
            for section in sections:
                self._translate_section(section, translate_entry)
            return

        print(
            f"Markdown parallel context: {len(sections)} sections "
            f"across {effective_workers} workers."
        )
        # Largest-first submission so the longest sequential chain starts
        # immediately (minimizes makespan); results are index-addressed, so
        # submission order never affects output order.
        ordered = sorted(sections, key=self._section_chars, reverse=True)
        run_parallel(
            lambda section: self._translate_section(section, translate_entry),
            ordered,
            effective_workers,
        )

    def _group_sections(self, pending):
        """Partition pending (index, batch) items into contiguous sections
        that balance worker occupancy against context coherence.

        Batches are first grouped into the finest heading-delimited units
        (full breadcrumb). Heading units are atomic: context accumulates in
        reading order inside them and never splits below a heading.
        Breadcrumb-less runs (documents without headings) larger than one
        worker share are windowed by char budget so they parallelize too.
        Contiguous units are then coalesced greedily up to one worker share
        (total chars / workers): small neighbors run sequentially on one
        translator clone with context carried across them, while big units
        keep a worker to themselves.
        """
        units = []
        current = []
        current_key = None
        for index, batch in pending:
            key = batch.breadcrumb or ""
            if current and key != current_key:
                units.append((current_key, current))
                current = []
            current.append((index, batch))
            current_key = key
        if current:
            units.append((current_key, current))

        total_chars = sum(self._section_chars(unit) for _, unit in units)
        share = max(1, total_chars // max(1, self.parallel_workers))

        windowed = []
        for key, unit in units:
            if key == "" and self._section_chars(unit) > share:
                windowed.extend(self._window_entries(unit, share))
            else:
                windowed.append(unit)

        sections = []
        section = []
        section_chars = 0
        for unit in windowed:
            unit_chars = self._section_chars(unit)
            if section and section_chars + unit_chars > share:
                sections.append(section)
                section = []
                section_chars = 0
            section.extend(unit)
            section_chars += unit_chars
        if section:
            sections.append(section)
        return sections

    @classmethod
    def _section_chars(cls, entries):
        return sum(cls._entry_chars(entry) for entry in entries)

    @staticmethod
    def _entry_chars(entry):
        _, batch = entry
        return sum(len(text) for text in batch.block_texts)

    @classmethod
    def _window_entries(cls, entries, share):
        """Chunk a contiguous run of (index, batch) entries into windows of
        roughly one worker share each; every window keeps at least one entry."""
        windows = []
        window = []
        window_chars = 0
        for entry in entries:
            entry_chars = cls._entry_chars(entry)
            if window and window_chars + entry_chars > share:
                windows.append(window)
                window = []
                window_chars = 0
            window.append(entry)
            window_chars += entry_chars
        if window:
            windows.append(window)
        return windows

    def _translate_section(self, section, translate_entry):
        translator = self._clone_translator_for_context()
        for index, batch in section:
            translate_entry(index, batch, translator)

    def _clone_translator_for_context(self):
        """Return a translator with its own context buffers so parallel
        sections do not share or clobber each other's context. Falls back to
        the shared model if the translator cannot be cloned."""
        if self.parallel_workers <= 1:
            return self.translate_model
        try:
            clone = copy(self.translate_model)
        except Exception:
            return self.translate_model
        if hasattr(clone, "context_list"):
            clone.context_list = []
        if hasattr(clone, "context_translated_list"):
            clone.context_translated_list = []
        if hasattr(clone, "create_convo"):
            # gemini keeps its context in the chat object, not those lists;
            # a shallow copy would share one conversation across sections,
            # which is a thread race and cross-section context bleed. The
            # epub loader's clone does the same.
            clone.create_convo()
        return clone

    def _assemble_render_items(self, render_items, batches, translated_batches):
        result = []
        for item_type, value in render_items:
            if item_type == "text":
                self._emit_pass_through(result, value)
                continue

            batch = batches[value]
            translated_texts = translated_batches[value] or []
            batch_text = "\n\n".join(batch.block_texts)

            if translated_texts:
                source_items = (
                    batch.block_texts
                    if len(translated_texts) == len(batch.block_texts)
                    else [batch_text]
                )
                for source_text, translated_text in zip(source_items, translated_texts):
                    self._emit_pair(result, source_text, translated_text)
            elif not self.single_translate:
                self._emit_untranslated(result, batch_text)

        return result

    # The three places a rendered file gets its pieces. Split out so a
    # reading-edition subclass can decide how a pair is laid out (blank
    # lines, heading identifiers, a language region around the translation)
    # without reimplementing the walk that pairs source with target — the
    # one thing that must never be guessed back from the rendered text.
    def _emit_pass_through(self, result, text):
        """A block that was never sent to the model, once, as it stood."""
        result.append(text)

    def _emit_pair(self, result, source_text, translated_text):
        """One source block and the translation that belongs to it."""
        if not self.single_translate:
            result.append(source_text)
        result.append(translated_text)

    def _emit_untranslated(self, result, source_text):
        """A batch with no translation yet: the source keeps its place."""
        result.append(source_text)

    def _translate_batch(self, batch_texts, breadcrumb="", translator=None):
        translator = translator if translator is not None else self.translate_model
        protected_items = []
        replacement_items = []
        for text in batch_texts:
            protected_text, replacements = self._protect_inline_markdown(text)
            protected_items.append(protected_text)
            replacement_items.append(replacements)

        translated_items = self._with_breadcrumb_context(
            breadcrumb,
            lambda: self._translate_list(protected_items, translator),
            translator,
        )
        if len(translated_items) != len(batch_texts):
            raise ValueError(
                f"Expected {len(batch_texts)} translations, got {len(translated_items)}"
            )
        if any(
            not isinstance(item, str) or not item.strip() for item in translated_items
        ):
            raise ValueError(
                "A nonempty Markdown block received a blank translation; rerun to resume."
            )
        return [
            self._restore_inline_markdown(translated_text, replacements)
            for translated_text, replacements in zip(
                translated_items,
                replacement_items,
            )
        ]

    def _translate_list(self, texts, translator=None):
        translator = translator if translator is not None else self.translate_model
        return translate_list_or_singles(translator, texts)

    @staticmethod
    def _is_heading(text):
        return bool(re.match(r"^#{1,6}\s+\S", text.strip()))

    @staticmethod
    def _heading_level(text):
        return len(re.match(r"^(#{1,6})", text.strip()).group(1))

    @staticmethod
    def _heading_label(text):
        label = re.sub(r"^#{1,6}\s+", "", text.strip())
        label = re.sub(r"[ \t]*\{#[A-Za-z0-9_-]+\}[ \t]*$", "", label)
        return label.strip("*_` ")

    def _update_heading_stack(self, heading_stack, heading_text):
        level = self._heading_level(heading_text)
        label = self._heading_label(heading_text)
        next_stack = heading_stack[: level - 1]
        next_stack.append(label)
        return next_stack

    @staticmethod
    def _breadcrumb(heading_stack):
        return " > ".join(item for item in heading_stack if item)

    @staticmethod
    def _batch_char_count(batch):
        return sum(len(block.text) for block in batch)

    def _would_exceed_chunk_budget(self, batch, next_block):
        if not batch or self._batch_is_heading_only(batch):
            return False
        return (
            self._batch_char_count(batch) + len(next_block.text)
            > self.md_chunk_char_budget
        )

    def _batch_is_heading_only(self, batch):
        return len(batch) == 1 and self._is_heading(batch[0].text)

    def _with_breadcrumb_context(self, breadcrumb, translate, translator=None):
        translator = translator if translator is not None else self.translate_model
        if not self.context_flag or not breadcrumb:
            return translate()
        if not getattr(translator, "context_flag", False):
            return translate()

        context_list = getattr(translator, "context_list", None)
        translated_list = getattr(translator, "context_translated_list", None)
        if not isinstance(context_list, list) or not isinstance(translated_list, list):
            return translate()

        context_marker = f"Markdown section context: {breadcrumb}"
        translated_marker = "Context acknowledged."
        context_list.append(context_marker)
        translated_list.append(translated_marker)
        try:
            return translate()
        finally:
            if context_marker in context_list:
                context_list.remove(context_marker)
            if translated_marker in translated_list:
                translated_list.remove(translated_marker)

    @staticmethod
    def _protect_inline_markdown(text):
        replacements = {}

        def replace(match):
            token = f"@@BBM_MD_PROTECT_{len(replacements)}@@"
            replacements[token] = match.group(0)
            return token

        patterns = [
            (INLINE_IMAGE, 0),
            (r"\[[^\]\n]+\]\([^)]+\)", 0),
            (r"(?<!`)`[^`\n]+`(?!`)", 0),
            (r"<https?://[^>\s]+>", 0),
            (r"[ \t]*\{#[A-Za-z0-9_-]+\}[ \t]*$", re.MULTILINE),
        ]
        protected = text
        for pattern, flags in patterns:
            protected = re.sub(pattern, replace, protected, flags=flags)
        return protected, replacements

    @staticmethod
    def _restore_inline_markdown(text, replacements):
        # Newest first: a later pass can wrap an earlier token, as the reading
        # edition's maths does around a "link" inside a formula
        # (`$[(v_0 + \Delta v)/c](2Mc \Delta v/r)$`, Purcell 261026).
        for token, original in reversed(replacements.items()):
            text = text.replace(token, original)
        return text

    def _save_temp_book(self):
        self.bilingual_temp_result = self._render_bilingual_result(
            translate_missing=False
        )

        self.save_file(self._temp_output_path(), self.bilingual_temp_result)
