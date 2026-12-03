"""Request-local model evidence for a saved Markdown batch."""

from contextlib import contextmanager
from contextvars import ContextVar

_wire = ContextVar("translation_wire_model", default=None)
_capture = ContextVar("translation_contributions", default=None)


@contextmanager
def capture_models(enabled):
    models = []
    token = _capture.set(models if enabled else None)
    sent = _wire.set(None)
    try:
        yield models
    finally:
        _wire.reset(sent)
        _capture.reset(token)


def record_model(model, units=1):
    models = _capture.get()
    if models is not None:
        models.extend([model] * units)


def discard_group():
    """None of the group's provisional answers survive its singles repair."""
    models = _capture.get()
    if models is not None:
        models.clear()


def wire_model(model):
    """Bind the exact outgoing argument, regardless of concurrent rotation."""
    if _capture.get() is not None:
        _wire.set(model)
    return model


def accept_wire_model(units=1):
    model = _wire.get()
    if model:
        record_model(model, units)
    _wire.set(None)
