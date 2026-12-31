"""The one failure type every stage of the bundle pipeline raises."""

import re

from book_maker.redaction import public_address, redact


def service_detail(detail):
    """Provider errors can contain signed download URLs as well as known keys."""
    return re.sub(
        r"https?://\S+", lambda m: public_address(m.group()), redact(detail), flags=re.I
    )


class PipelineError(RuntimeError):
    """A stage could not finish, with a message meant for the operator.

    Carries the stage it happened in so the harness can print the single
    `{stage} failed: {detail}` line without every raise site repeating the
    template. Nothing on this path is retried: a bundle stage either
    produced its artifact or it did not, and the recovery is a decision
    (edit the source, install pandoc, check the provider job), never
    another automatic attempt.
    """

    def __init__(self, detail, stage=None, *, exit_code=1):
        super().__init__(str(detail))
        self.exit_code = exit_code
        self.stage = stage
        self.detail = str(detail)
