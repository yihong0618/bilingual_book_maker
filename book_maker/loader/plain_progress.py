"""File I/O and binding facts, not a common loader checkpoint format."""

import json
from contextlib import contextmanager
from pathlib import Path

from book_maker.files import replacement_for, sha256_text

NO_PROGRESS = "No saved progress for {book}; starting from the beginning."
SHARED_PROGRESS = (
    "{path} cannot be checked against {book}: it was saved by an older version, or it belongs to another "
    "book of the same name. It is not used and not changed. Run without --resume to start from the beginning."
)
UNVERIFIED_PROGRESS = (
    "The saved progress in {path} was made for another source, batch size, language, prompt or set of pinned terms, or by an older "
    "version, so it is not used. Move the file aside and run without --resume to start over."
)


class PlainCheckpointRefused(ValueError):
    pass


def progress_path(source):
    source = Path(source)
    return source.with_name(f".{source.name}.temp.bin")


def checkpoint_paths(source, sample):
    """Separate sample writes; older releases kept samples at the full path."""
    full = progress_path(source)
    if sample is None:
        return full, full
    path = full.with_name(f"{full.name}.sample-{sample}")
    return path, path if path.exists() else full


def usable_text(value):
    return isinstance(value, str) and bool(value.strip())


def translate_text(model, text):
    from book_maker.request_retry import request_attempts

    for attempt in request_attempts():
        reply = model.translate(text)
        with attempt:
            if not usable_text(reply):
                raise ValueError("The translation was empty")
            return reply


def settings(source_sha256, language, prompt, **grouping):
    return {
        "source_sha256": source_sha256,
        "language": language,
        "prompt_sha256": sha256_text(
            json.dumps(prompt, ensure_ascii=False, sort_keys=True)
        ),
        **grouping,
    }


def resume_available(path, source):
    if path.exists():
        return True
    legacy = Path(source).with_name(f".{Path(source).stem}.temp.bin")
    if legacy.exists():
        # Even a valid-looking prefix in the old shared file may belong to
        # another format. Name the actual file without interpreting it.
        raise PlainCheckpointRefused(SHARED_PROGRESS.format(path=legacy, book=source))
    print(NO_PROGRESS.format(book=source))
    return False


@contextmanager
def read_progress(path):
    try:
        yield json.loads(path.read_text(encoding="utf-8"))
    except (KeyError, ValueError, OSError, IndexError, TypeError):
        raise PlainCheckpointRefused(UNVERIFIED_PROGRESS.format(path=path)) from None


def write_progress(path, payload, *, sample_fields=None):
    # A fresh repeat of the very same sample can itself be interrupted.
    # Do not replace a longer prefix with the first batch (or an empty
    # exception save). Full runs pay no additional read.
    if sample_fields and path.exists():
        binding, units = sample_fields
        try:
            previous = json.loads(path.read_text(encoding="utf-8"))
            if previous[binding] == payload[binding] and len(previous[units]) > len(
                payload[units]
            ):
                return
        except (KeyError, ValueError, TypeError):
            pass  # a malformed file is not a longer saved sample
    with replacement_for(path) as candidate:
        with candidate.open("w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False)
