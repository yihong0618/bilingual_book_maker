"""Anthropic's Message Batches API under the ordinary translation loop.

`--batch-api` (anthropic format, Markdown books and the `--to-epub` route,
no context): every translation request is sent as part of one Message
Batch at half price, instead of one request at a time. Nothing in the
loader's translation code is duplicated for it. The run goes through the
book twice:

1. collect -- the loader translates as usual, but the Claude translator
   hands each request to this queue, which records the
   request and raises `BatchPending` instead of sending it. The loader
   skips that batch and goes on.
2. replay -- after the batch has been submitted, has ended and its results
   are stored, the loader translates again. Each request that was in the
   batch gets its stored reply; anything new (the loader's repair of a
   misaligned reply, one paragraph at a time) and repairable failures go
   live. A refusal stops the run with the receipt intact.

The EPUB loader cannot skip a request and go on: it has several dispatch
paths and rewrites the book as it goes. It collects with a throwaway copy
of itself instead, and the queue's `stand_in` switch makes the translator
answer every request with its own source text after recording it
(`Claude.translate`), so that copy walks the whole book exactly as the
real pass will, sending nothing and writing nothing.

A request is identified by the hash of its effective body, the JSON the
SDK would send, so the replay finds exactly what the collection recorded.
That only holds when a request depends on nothing but its own text, which
is why `--use_context` is refused with the flag.

The submission costs money, so it is guarded like a Datalab submission: a
`submitting` record is on disk before the create call goes out, the call is
retried only on a confirmed 429, and a create whose outcome is unknown leaves the
record and refuses to submit again until a person has looked. The batch id
is written the moment it exists; a rerun polls that batch instead of
submitting another. Polling and reading results are patient (owner ruling
260907: never give up while the error is not fatal).
"""

import hashlib
import json
import os
import time
from pathlib import Path

from rich import print

from ..redaction import public_address, redact
from ..request_retry import RequestRefused, refused_by_provider, request_attempts
from .reasoning import ANTHROPIC_NO_THINKING_CONTROLS, names_refused_thinking

# Anthropic's limits are 100,000 requests or 256 MB per batch; well under
# both, so one book is a handful of batches at most and a request body
# never has to be measured against the edge.
MAX_REQUESTS_PER_BATCH = 10_000
MAX_BYTES_PER_BATCH = 100 * 1024 * 1024

POLL_SECONDS = 30
SUBMIT_UNKNOWN = (
    "The Message Batch submission recorded in {path} has no batch id: the "
    "create request was sent and its outcome is unknown, so it may have been "
    "accepted and billed. Check the batches in the Anthropic console "
    "(https://console.anthropic.com/workspaces/default/batches). If one was "
    'created, add {{"id": "<its id>", "keys": <the "keys" of "submitting">}} '
    'to the file\'s "batches" list; either way, then set "submitting" to '
    "null and run again."
)
PARALLEL_SET_ASIDE = (
    "--batch-api: --parallel-workers is set aside; the batch answers the "
    "requests together, and the book is then written one request at a time"
)
STATE_OTHER_ENDPOINT = (
    "{path} records Message Batches made at {old} with {old_model}; this run "
    "uses {new} with {new_model}. Move the file aside to start new batches."
)


def state_path_beside(resume_state):
    """`<resume state>.claude-batch.json`: where a run keeps its Message Batches.

    Beside the loader's resume file, so on the `--to-epub` route the batches
    live and resume with the rest of the bundle's translation state.
    """
    state = Path(resume_state)
    return state.with_name(f"{state.stem}.claude-batch.json")


def guard_live_requests(path, refusal=SystemExit):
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
    raise refusal(
        f"{path} may contain paid Message Batches. Rerun with --batch-api and "
        "the original settings to collect them. If submission is uncertain, "
        "check the batch id with the provider first."
    )


class BatchPending(BaseException):
    """Control flow, not a failure: the request was recorded for the batch.

    A BaseException so that no `except Exception` on the way out -- a
    retry, a fallback to single paragraphs, the loader's own handler --
    can mistake it for an API error and act on it.
    """


class BatchFailed(Exception):
    """The batch could not be submitted or read; the message says why."""


def effective_body(params):
    """The JSON body the SDK would send for `messages.create(**params)`.

    `extra_body` is the SDK's merge into the top level of the request, so
    it is merged here too; absent values are dropped as the SDK drops
    them. This is both what is hashed and what a batch request carries.
    """
    body = {
        key: value
        for key, value in params.items()
        if key not in ("extra_body", "extra_headers", "timeout") and value is not None
    }
    body.update(params.get("extra_body") or {})
    return body


def request_key(body):
    """A batch `custom_id` (64 hex characters) for one request body."""
    canonical = json.dumps(
        body, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def usable_reply(stop_reason, text):
    """Only a finished answer containing text can stand in the book."""
    return stop_reason not in (
        "max_tokens",
        "refusal",
        "pause_turn",
        "tool_use",
    ) and bool(text.strip())


def check_refusal(result):
    """A stored provider refusal is as final as a live one.

    Except a model that does not take the `thinking` value of --no-thinking:
    that is negotiated, and the negotiation needs a live request.
    """
    if not result:
        return
    reason = (result.get("message") or {}).get("stop_reason")
    if result.get("type") == "errored":
        detail = result.get("error") or {}
        detail = detail.get("error") or detail
        reason = detail.get("type")
        if reason == "invalid_request_error" and any(
            names_refused_thinking(detail.get("message"), control)
            for control in ANTHROPIC_NO_THINKING_CONTROLS
        ):
            return
    if reason in (
        "refusal",
        "authentication_error",
        "permission_error",
        "invalid_request_error",
        "not_found_error",
        "request_too_large",
        "billing_error",
    ):
        raise RequestRefused(
            f"Anthropic Message Batch: {reason}. The receipt was kept; no live repair was sent."
        )


def usable(result):
    """Whether a stored result can stand in for a live reply."""
    if not result or result.get("type") != "succeeded":
        return False
    message = result.get("message") or {}
    text = "".join(
        block.get("text") or ""
        for block in message.get("content") or []
        if block.get("type") == "text"
    )
    return usable_reply(message.get("stop_reason"), text)


class ClaudeBatchQueue:
    """One book's Message Batches: what was asked, sent and answered."""

    COLLECT = "collect"
    REPLAY = "replay"

    def __init__(
        self, state_path, *, endpoint, model, sleep=time.sleep, environment_base=False
    ):
        self.state_path = Path(state_path)
        self.endpoint = endpoint
        self.model = model
        self.mode = self.COLLECT
        # Set while the EPUB loader's collection copy walks the book: the
        # translator records each request and answers it with its source.
        self.stand_in = False
        self.collected_extra_body = None
        self.pending = {}
        self.sleep = sleep
        self._legacy_gateway = False
        self.state = self._load(environment_base)

    # -- the translator's side ----------------------------------------
    def request(self, params):
        """The stored reply for `params` as a `Message`, or None to go live.

        In collect mode a request with no stored result is recorded and
        `BatchPending` raised; one whose stored result is unusable is
        neither recorded again nor sent -- the replay sends it live.
        """
        body = effective_body(params)
        key = request_key(body)
        result = self.state["results"].get(key)
        check_refusal(result)
        if usable(result):
            from anthropic.types import Message

            return Message.model_validate(result["message"])
        if self.mode == self.COLLECT:
            self.collect(params)
            raise BatchPending(key)
        return None

    def collect(self, params):
        """Record `params` for the next batch unless it is already answered.

        A request with any stored result -- usable or not -- or one already
        in a submitted batch is not recorded again: the first is answered
        from the store or sent live by the replay, the second is waited for.
        """
        body = effective_body(params)
        key = request_key(body)
        check_refusal(self.state["results"].get(key))
        if key not in self.state["results"] and not self._submitted(key):
            self.pending[key] = body

    # -- the loader's side --------------------------------------------
    def run(self, client, note_usage=None):
        """Submit what was collected, wait for every batch, store results.

        `note_usage(message)` is called once per stored reply, so the run's
        meter counts the original tokens at the batch rate.
        """
        self._refuse_unknown_submission()
        client = client.with_options(max_retries=0)
        if self._legacy_gateway:
            # Resolve old IDs (and check their result keys) before spending
            # anything at an address the old receipt could not identify.
            print(
                "The old receipt did not record ANTHROPIC_BASE_URL. "
                "Recovering its batches with the current setting."
            )
            self._collect_batches(client, note_usage)
        keys = [key for key in self.pending if not self._submitted(key)]
        for chunk in self._chunks(keys):
            self._submit(client, chunk)
        self._collect_batches(client, note_usage)
        self.pending = {}
        self.mode = self.REPLAY

    def _collect_batches(self, client, note_usage):
        for batch in self.state["batches"]:
            if batch.get("collected"):
                # Earlier versions marked a clean but short download complete.
                if all(key in self.state["results"] for key in batch["keys"]):
                    continue
                print(
                    f"Message Batch {batch['id']} has missing results; reading it again."
                )
            self._wait(client, batch)
            self._collect(client, batch, note_usage)

    def summary(self):
        results = self.state["results"].values()
        good = sum(1 for result in results if usable(result))
        return good, len(self.state["results"]) - good

    # -- state ----------------------------------------------------------
    def _load(self, environment_base):
        if self.state_path.is_file():
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
            recorded = state.get("endpoint", "")
            identity = state.get("endpoint_digest", request_key(recorded))
            # 1.3.4 let the SDK resolve ANTHROPIC_BASE_URL but wrote the
            # default host. An explicit override never gets this exception.
            self._legacy_gateway = (
                environment_base
                and recorded == "https://api.anthropic.com"
                and recorded != self.endpoint
                and "endpoint_digest" not in state
                and bool(state.get("batches"))
            )
            if state.get("model") != self.model or (
                identity != request_key(self.endpoint) and not self._legacy_gateway
            ):
                raise BatchFailed(
                    STATE_OTHER_ENDPOINT.format(
                        path=self.state_path,
                        old=public_address(recorded),
                        old_model=state.get("model"),
                        new=public_address(self.endpoint),
                        new_model=self.model,
                    )
                )
            state.update(self._endpoint_fields())
            state.setdefault("batches", [])
            state.setdefault("results", {})
            state.setdefault("submitting", None)
            return state
        return {
            **self._endpoint_fields(),
            "model": self.model,
            "batches": [],
            "submitting": None,
            "results": {},
        }

    def _endpoint_fields(self):
        # Bind even a default-host receipt so it cannot be mistaken for 1.3.4.
        return {
            "endpoint": public_address(self.endpoint),
            "endpoint_digest": request_key(self.endpoint),
        }

    def _save(self):
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        partial = self.state_path.with_name(self.state_path.name + ".part")
        partial.write_text(
            json.dumps(self.state, ensure_ascii=False, indent=1), encoding="utf-8"
        )
        os.replace(partial, self.state_path)

    def _submitted(self, key):
        return any(key in batch.get("keys", ()) for batch in self.state["batches"])

    def _refuse_unknown_submission(self):
        if self.state.get("submitting"):
            raise BatchFailed(SUBMIT_UNKNOWN.format(path=self.state_path))

    def _chunks(self, keys):
        chunk, size = [], 0
        for key in keys:
            length = (
                len(json.dumps(self.pending[key], ensure_ascii=False).encode("utf-8"))
                + 100
            )
            if chunk and (
                len(chunk) >= MAX_REQUESTS_PER_BATCH
                or size + length > MAX_BYTES_PER_BATCH
            ):
                yield chunk
                chunk, size = [], 0
            chunk.append(key)
            size += length
        if chunk:
            yield chunk

    # -- the API ----------------------------------------------------------
    def _submit(self, client, keys):
        from anthropic import APIStatusError

        requests = [{"custom_id": key, "params": self.pending[key]} for key in keys]
        attempts = request_attempts()
        attempts.sleep = self.sleep
        for attempt in attempts:
            self.state["submitting"] = {
                "keys": keys,
                "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            self._save()
            try:
                # No SDK retry: a timeout may hide an accepted, billed job.
                batch = client.with_options(
                    max_retries=0, timeout=600
                ).messages.batches.create(requests=requests)
                break
            except APIStatusError as err:
                if err.status_code == 429 or refused_by_provider(err):
                    # Definitely rejected. A stop during backoff must not
                    # leave an uncertain submission behind.
                    self.state["submitting"] = None
                    self._save()
                    if err.status_code == 429:
                        with attempt:
                            raise
                        continue
                    raise BatchFailed(
                        f"Anthropic refused the Message Batch ({err.status_code}): {redact(err)}"
                    ) from None
                raise BatchFailed(SUBMIT_UNKNOWN.format(path=self.state_path)) from None
            except Exception:
                raise BatchFailed(SUBMIT_UNKNOWN.format(path=self.state_path)) from None
        self.state["batches"].append(
            {
                "id": batch.id,
                "keys": keys,
                "submitted_at": self.state["submitting"]["at"],
            }
        )
        self.state["submitting"] = None
        self._save()
        print(
            f"Message Batch {batch.id}: {len(keys)} requests submitted "
            f"(results within 24 hours, usually minutes; state in "
            f"{self.state_path})"
        )

    def _patiently(self, what, call):
        """Polling and result reads can safely repeat; batch creation cannot."""
        attempts = request_attempts()
        attempts.sleep = self.sleep
        try:
            return attempts(call)
        except Exception as error:
            if refused_by_provider(error):
                raise BatchFailed(f"{what}: {redact(error)}") from None
            raise

    def _wait(self, client, batch):
        said = None
        while True:
            current = self._patiently(
                f"reading Message Batch {batch['id']}",
                lambda: client.messages.batches.retrieve(batch["id"]),
            )
            if current.processing_status == "ended":
                return
            counts = current.request_counts
            line = (
                f"Message Batch {batch['id']}: {current.processing_status}, "
                f"{counts.processing} processing, {counts.succeeded} succeeded, "
                f"{counts.errored} errored"
            )
            if line != said:
                print(line)
                said = line
            self.sleep(POLL_SECONDS)

    def _collect(self, client, batch, note_usage):
        def read():
            entries = list(client.messages.batches.results(batch["id"]))
            if len(entries) != len(batch["keys"]) or {
                e.custom_id for e in entries
            } != set(batch["keys"]):
                raise ValueError(
                    f"Message Batch {batch['id']} results do not match the submitted IDs; reading again"
                )
            return entries

        entries = self._patiently(f"reading the results of {batch['id']}", read)
        counts = {}
        for entry in entries:
            result = entry.result
            stored = {"type": result.type}
            if result.type == "succeeded":
                stored["message"] = result.message.model_dump(mode="json")
                if (
                    note_usage is not None
                    and entry.custom_id not in self.state["results"]
                ):
                    note_usage(result.message)
            elif result.type == "errored":
                detail = result.error.model_dump(mode="json")
                reason = detail.get("error") or {}
                if "message" in reason:
                    reason["message"] = redact(reason["message"])
                stored["error"] = detail
            self.state["results"][entry.custom_id] = stored
            kind = (
                result.type
                if usable(stored) or result.type != "succeeded"
                else (f"succeeded but {result.message.stop_reason}")
            )
            counts[kind] = counts.get(kind, 0) + 1
        batch["collected"] = True
        self._save()
        # Persist every sibling answer before stopping, but do not poll
        # another batch or start live repairs after a definitive refusal.
        for key in batch["keys"]:
            check_refusal(self.state["results"][key])
        tally = ", ".join(f"{count} {kind}" for kind, count in sorted(counts.items()))
        print(f"Message Batch {batch['id']} ended: {tally or 'no results'}")
