"""File I/O and binding facts, not a common loader checkpoint format."""

import json
from contextlib import contextmanager
from pathlib import Path

from book_maker.files import replacement_for, sha256_text

UNVERIFIED_PROGRESS = (
    "Cannot verify the progress in {path} for this book and these settings. "
    "Move the file aside and run without --resume to start over."
)


class PlainCheckpointRefused(ValueError):
    pass


def progress_path(source):
    source = Path(source)
    return source.with_name(f".{source.name}.temp.bin")


def settings(source_sha256, language, prompt, **grouping):
    return {
        "source_sha256": source_sha256,
        "language": language,
        "prompt_sha256": sha256_text(
            json.dumps(prompt, ensure_ascii=False, sort_keys=True)
        ),
        **grouping,
    }


@contextmanager
def read_progress(path, source):
    legacy = Path(source).with_name(f".{Path(source).stem}.temp.bin")
    if not path.exists() and legacy.exists():
        # Even a valid-looking prefix in the old shared file may belong to
        # another format. Name the actual file without interpreting it.
        raise PlainCheckpointRefused(UNVERIFIED_PROGRESS.format(path=legacy))
    try:
        yield json.loads(path.read_text(encoding="utf-8"))
    except (KeyError, ValueError, OSError, IndexError, TypeError):
        raise PlainCheckpointRefused(UNVERIFIED_PROGRESS.format(path=path)) from None


def write_progress(path, payload):
    with replacement_for(path) as candidate:
        with candidate.open("w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False)
