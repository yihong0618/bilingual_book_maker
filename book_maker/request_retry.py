"""Wait out transient request failures, not fatal errors or answered rungs."""

import asyncio
import inspect
import logging
import threading
from queue import Empty, Queue
from contextlib import contextmanager
from contextvars import ContextVar
import time

from tenacity import Retrying, retry, retry_if_exception, stop_never, wait_exponential

from .redaction import redact

logger = logging.getLogger(__name__)


class _WorkerStopped(BaseException):
    """A sibling already reported the cause; do not retry or report this one."""


class _RunSignal:
    def __init__(self):
        self.event = threading.Event()
        self.lock = threading.Lock()
        self.cause = None

    def stop(self, cause):
        with self.lock:
            if self.cause is None:
                self.cause = cause
                self.event.set()


_active_signal = ContextVar("translation_run_signal", default=None)


def check_running():
    signal = _active_signal.get()
    if signal is not None and signal.event.is_set():
        raise _WorkerStopped()


@contextmanager
def accepting_result():
    """A stop and a local checkpoint commit cannot cross each other."""
    signal = _active_signal.get()
    if signal is None:
        yield
    else:
        with signal.lock:
            check_running()
            yield


def checked_requests(items):
    for item in items:
        check_running()
        yield item


def run_parallel(work, items, workers, accept=None):
    """Stop queued work without tying process exit to an in-flight socket."""
    signal = _RunSignal()
    jobs = Queue()
    for item in items:
        jobs.put(item)
    worker_count = min(workers, jobs.qsize())
    completed = Queue()
    done = object()

    def run():
        token = _active_signal.set(signal)
        try:
            while not signal.event.is_set():
                try:
                    item = jobs.get_nowait()
                except Empty:
                    break
                check_running()
                completed.put(work(item))
        except _WorkerStopped:
            pass
        except BaseException as error:
            signal.stop(error)
        finally:
            _active_signal.reset(token)
            completed.put(done)

    # Executor threads are joined at interpreter shutdown even when their
    # executor is not. These workers own no finalization or recovery writes.
    try:
        for _ in range(worker_count):
            threading.Thread(target=run, daemon=True).start()
        while worker_count:
            result = completed.get()
            if signal.cause is not None:
                raise signal.cause
            if result is done:
                worker_count -= 1
            elif accept is not None:
                accept(result)
    except BaseException as error:
        signal.stop(error)
        raise signal.cause from None


def _sleep(seconds):
    signal = _active_signal.get()
    if signal is None:
        time.sleep(seconds)
    elif signal.event.wait(seconds):
        raise _WorkerStopped()


async def _async_sleep(seconds):
    if _active_signal.get() is None:
        await asyncio.sleep(seconds)
    else:
        await asyncio.to_thread(_sleep, seconds)


# The longest single wait between attempts, in seconds. Waits grow
# exponentially up to this and then stay there: five minutes is long enough
# to sit out a rate limit and short enough that a provider coming back is
# noticed within one.
RETRY_WAIT_CAP = 300

# Errors that will not clear by waiting, matched by class name so this module
# imports no provider SDK: a rejected key, a request the endpoint will refuse
# in exactly the same words next time, a model that does not exist. Every
# other failure — 429, timeout, dropped connection, 5xx, a bare
# RequestException — is weather, and is waited out.
FATAL_ERROR_NAMES = frozenset(
    {
        "AuthenticationError",
        "PermissionDeniedError",
        "BadRequestError",
        "InvalidRequestError",
        "NotFoundError",
        "UnprocessableEntityError",
        "ModelUnavailable",
        "RequestRefused",
    }
)

# The 4xx answers that are weather all the same: the request timed out,
# collided with another, or was rate limited. Every other 4xx is the
# provider's last word on this key, account, model or request.
TRANSIENT_CLIENT_STATUSES = frozenset({408, 409, 429})


# A rejected optional handoff is not a rejected translation. Only these
# account/model statuses stop the book; a size or shape complaint means the
# existing window cannot be sent again.
HANDOFF_REFUSALS = frozenset({401, 402, 403, 404})
HANDOFF_WINDOW_REJECTED = frozenset({400, 413, 422})


class RequestRefused(RuntimeError):
    """A provider's definitive no, from a route with no SDK error classes.

    A bare HTTP client has one error for every status, and some SDKs one
    class for every 4xx; `raise_if_refused` sorts their statuses by the
    rule above so that a rejected key stops the run like everywhere else.
    """

    user_facing = True  # its message is the whole explanation: no traceback


def refused_by_provider(error):
    """Prefer the wire status; use SDK class names only without one."""
    if isinstance(getattr(error, "__cause__", None), RequestRefused):
        return True  # SDK wrapped a rejected destination as a connection error.
    status = getattr(error, "status_code", None)
    if not isinstance(status, int):
        status = getattr(getattr(error, "response", None), "status_code", None)
    if not isinstance(status, int) and isinstance(getattr(error, "code", None), int):
        status = getattr(error, "code", None)
    if isinstance(status, int):
        return is_refusal(status)
    return (
        isinstance(error, RequestRefused) or type(error).__name__ in FATAL_ERROR_NAMES
    )


ENDPOINT_REFUSED = "The endpoint refused the request: {detail}"


def refusal_message(error):
    if isinstance(error.__cause__, RequestRefused):
        error = error.__cause__
    detail = " ".join(redact(error).splitlines())
    if getattr(error, "user_facing", False):
        return detail
    return ENDPOINT_REFUSED.format(detail=detail)


def is_refusal(status):
    """Whether an HTTP status is the provider's last word, not weather."""
    return 400 <= status < 500 and status not in TRANSIENT_CLIENT_STATUSES


def raise_if_refused(provider, status, detail):
    """Raise `RequestRefused` when an HTTP `status` will not clear by waiting.

    Returns for anything else, so the caller raises its own transport error
    for a transient status and the policy waits that out. `detail` is the
    provider's reason, masked before it is shortened so that no part of a
    key survives the cut. The original error is not chained: its text may
    hold whatever the provider echoed back.
    """
    if is_refusal(status):
        reason = " ".join(redact(detail).split())[:300]
        raise RequestRefused(
            f"{provider} refused the request (HTTP {status}): {reason}"
        ) from None


# Failures that are ours, not the provider's, and that the next attempt would
# reproduce exactly. A `TypeError` here is this process calling `translate`
# with an argument list the route does not have — patient retrying of that is
# an infinite loop, not tolerance. Deliberately narrow: `ValueError` is *not*
# in here, because reply parsing raises those on an answer the next attempt
# may well get right. KeyboardInterrupt and SystemExit are never swallowed —
# Ctrl-C during an hours-long wait has to stop the run.
FATAL_ERROR_TYPES = (TypeError, KeyboardInterrupt, SystemExit)


def _is_retryable(error):
    """Whether waiting could plausibly change the answer."""
    if not isinstance(error, Exception) or isinstance(error, FATAL_ERROR_TYPES):
        return False
    return not refused_by_provider(error)


def _say_retrying(retry_state):
    """One line per retry, so a long tolerance does not look like a hang."""
    check_running()
    error = retry_state.outcome.exception()
    logger.warning(
        "retrying after %s (%s) — attempt %d, waiting %.0fs",
        type(error).__name__,
        redact(error),
        retry_state.attempt_number,
        retry_state.next_action.sleep,
    )


def _policy(unless=(), deadline=None):
    """Retry one request indefinitely. An answered rung belongs to its caller.

    A deadline is the PDF role pass's monotonic time budget: shorten the
    final wait to fit, then propagate the last error unchanged.
    """
    backoff = wait_exponential(multiplier=1, min=1, max=RETRY_WAIT_CAP)

    def bounded_wait(state):
        return max(0, min(backoff(state), deadline - time.monotonic()))

    def before_sleep(state):
        _say_retrying(state)
        if (
            deadline is not None
            and time.monotonic() + state.next_action.sleep >= deadline
        ):
            _sleep(max(0, deadline - time.monotonic()))
            raise state.outcome.exception()

    return dict(
        retry=retry_if_exception(
            lambda e: _is_retryable(e) and not isinstance(e, unless)
        ),
        wait=backoff if deadline is None else bounded_wait,
        stop=(
            stop_never
            if deadline is None
            else lambda state: time.monotonic() >= deadline
        ),
        before=lambda _: check_running(),
        before_sleep=before_sleep,
        reraise=True,
    )


def patient_retry(*, unless=()):
    """Decorate one sync or async request with the shared retry policy."""

    def decorate(fn):
        sleep = _async_sleep if inspect.iscoroutinefunction(fn) else _sleep
        return retry(sleep=sleep, **_policy(unless=unless))(fn)

    return decorate


def request_attempts(*, unless=(), deadline=None):
    """Attempts for a call that has per-request state or a time budget."""
    return Retrying(sleep=_sleep, **_policy(unless=unless, deadline=deadline))
