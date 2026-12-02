"""Byte fingerprints and same-directory atomic replacement."""

import hashlib
import os
import stat
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_text(text):
    return sha256_bytes(text.encode("utf-8"))


def sha256_file(path):
    with open(path, "rb") as handle:
        return sha256_stream(handle)


def sha256_stream(handle):
    digest = hashlib.sha256()
    for chunk in iter(lambda: handle.read(1 << 20), b""):
        digest.update(chunk)
    return digest.hexdigest()


@contextmanager
def replacement_for(destination):
    """Commit a unique sibling after all writes, retaining output permissions."""
    destination = Path(destination)
    try:
        mode = stat.S_IMODE(destination.stat().st_mode)
    except FileNotFoundError:
        mode = None
    candidate = destination.with_name(f".{uuid4().hex}.tmp")
    # Reserve the name; the serializer opens its own write handle.
    fd = os.open(candidate, os.O_CREAT | os.O_EXCL, mode if mode is not None else 0o666)
    try:
        os.close(fd)
        yield candidate
        if mode is not None:
            candidate.chmod(mode)
        os.replace(candidate, destination)
    finally:
        candidate.unlink(missing_ok=True)
