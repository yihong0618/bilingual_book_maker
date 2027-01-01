"""Datalab Convert, the hosted engine of the `--to-epub` route.

The alternative to docling (`--pdf-parser datalab`): no models run here,
the PDF is sent to Datalab and its Markdown, equations as TeX and figures
as pictures, comes back into the bundle through the importer, which
rewrites Datalab's own forms (`datalab_markdown`). Retired 260921 when
docling became the only parser, restored 261026 as a second engine (owner:
"an alternative to local ocr and pdf processing stage ... datalab").

The whole reason this file is careful is that a submission costs money per
book. So:

* the job handle is written to disk the moment it exists, before the first
  poll, and a later run polls that handle instead of submitting again;
* a submission whose outcome is not known -- the connection died, or a 200
  came back without a job handle in it -- leaves a marker and refuses to
  resubmit until a person has checked the provider;
* a definite refusal (bad key, invalid request) is fatal immediately: no
  retry could turn a 401 into a conversion.

Captions and chart digitization stay off. Both have been measured producing
confident wrong content, and a translation would then carry it.
"""

import base64
import binascii
import json
import os
import re
import shutil
import time
from pathlib import Path
from uuid import uuid4

from book_maker.files import replacement_for
from book_maker.request_retry import TRANSIENT_CLIENT_STATUSES, request_attempts
from book_maker.redaction import remember, public_address
from urllib.parse import unquote, urljoin, urlparse

from .bundle import (
    EXTRACTION_JOB,
    SUBMIT_UNKNOWN,
    contained_path,
    sha256_file,
    zero_based_pages,
)
from .errors import PipelineError, service_detail
from .importer import guard_source_replacement, import_markdown
from .messages import (
    DATALAB_KEY_MISSING,
    EXTRACTION_UNVERIFIED,
    DATALAB_POLL_ORIGIN,
    SOURCE_REASON_EXTRACT,
    SUBMISSION_UNKNOWN,
)
from .preflight import REFERENCE_IMAGE

STAGE = "extract"
PARSER = "datalab"
KEY_VARIABLE = "DATALAB_API_KEY"

API_URL = "https://www.datalab.to/api/v1/convert"

# Balanced mode, Markdown with page markers and real images; no invented
# captions, no chart digitization, no second chunks request for crops.
REQUEST = {
    "output_format": "markdown",
    "mode": "balanced",
    "paginate": "true",
    "disable_image_extraction": "false",
    "disable_image_captions": "true",
}

RUNNING_STATUSES = {"processing", "queued", "pending", "running", None}
FAILED_STATUSES = {"failed", "error"}

IMAGE_LINK = re.compile(r"!\[[^\]\n]*\]\(([^)\n]+)\)")


def request_for(page_range=None):
    """The form fields one conversion is sent with: what a bundle is
    compared against on a rerun (`stages._verdict`), so a changed request
    is extracted again rather than reused."""
    data = dict(REQUEST)
    # Datalab counts pages from 0; the route counts from 1.
    converted = zero_based_pages(page_range)
    if converted:
        data["page_range"] = converted
    return data


def matches_request(saved, data, page_range):
    if saved == data:
        return True
    if not page_range:
        return False
    # Older receipts sent each range separately, even where they overlap.
    # Reconstruct exactly that wire spelling, keeping every other field.
    old = ",".join(zero_based_pages(part) for part in page_range.split(","))
    return saved == dict(data, page_range=old)


def extract_pdf(
    bundle,
    pdf_path,
    *,
    pandoc,
    api_key=None,
    session=None,
    api_url=API_URL,
    page_range=None,
    reason=SOURCE_REASON_EXTRACT,
    poll_interval=5.0,
    wait_timeout=None,
    sleep=time.sleep,
    monotonic=time.monotonic,
):
    """Convert one PDF to Markdown in `bundle`, resuming an existing job.

    The key is `api_key`, else `$DATALAB_API_KEY`, asked for only here --
    a bundle that is reused never needs one. An edited `source.md` is
    refused before anything is sent (`guard_source_replacement`), and asked
    again by the import once the conversion is back.
    """
    pdf = Path(pdf_path)
    if not pdf.is_file():
        raise PipelineError(f"no PDF at {pdf}", stage=STAGE)
    api_key = api_key or os.environ.get(KEY_VARIABLE, "").strip()
    if not api_key:
        raise PipelineError(DATALAB_KEY_MISSING, stage=STAGE)
    guard_source_replacement(bundle, STAGE, reason)
    session = session if session is not None else _requests_session()

    bundle.create()
    remember(api_key)
    fingerprint = sha256_file(pdf)
    data = request_for(page_range)
    job = _existing_job(bundle, fingerprint, data, page_range)
    unknown = bundle.work_file(SUBMIT_UNKNOWN)
    if unknown.is_file():
        # A crash after the atomic handle write can leave both records.
        try:
            marker = json.loads(unknown.read_bytes())
        except (ValueError, OSError):
            marker = None
        if not (
            job
            and job.get("submission")
            and isinstance(marker, dict)
            and marker.get("submission") == job["submission"]
        ):
            raise PipelineError(SUBMISSION_UNKNOWN, stage=STAGE)
        _clear_unknown(bundle)
    try:
        if job is None:
            if data.get("page_range"):
                from .pdf_common import check_page_end
                import pymupdf

                try:
                    with pymupdf.open(pdf) as document:
                        check_page_end(page_range, len(document))
                except (RuntimeError, ValueError) as error:
                    raise PipelineError(
                        f"Cannot count PDF pages: {error}", stage=STAGE
                    ) from None
            bundle.set_stage(STAGE, "running")
            for attempt in request_attempts():
                try:
                    job = _submit(
                        bundle, pdf, fingerprint, session, api_key, api_url, data
                    )
                except _NotAccepted as error:
                    with attempt:
                        raise error
                else:
                    break
        else:
            print(
                f"Resuming Datalab job {job.get('request_id') or public_address(job['check_url'])}"
            )
        payload = _poll(
            session,
            api_key,
            job,
            api_url,
            poll_interval=poll_interval,
            wait_timeout=wait_timeout,
            sleep=sleep,
            monotonic=monotonic,
        )
        payload = _with_result_body(session, payload)
        return _write_extraction(bundle, pdf, payload, job, pandoc, page_range, reason)
    except (PipelineError, KeyboardInterrupt, OSError):
        # The job handle stays on disk -- a failure here is a reason to look
        # at the job, never a reason to buy another one.
        bundle.set_stage(STAGE, "failed")
        raise


# -- submission ---------------------------------------------------------
def _requests_session():
    try:
        import requests
    except ImportError as err:  # pragma: no cover - dependency is declared
        raise PipelineError(
            f"the requests package is required for Datalab extraction: {err}",
            stage=STAGE,
        )
    # A plain session on purpose. A transparent retry adapter would repeat
    # the POST for us, which is the one thing that must never happen here.
    return requests.Session()


def _existing_job(bundle, fingerprint, data, page_range):
    """The job this bundle already paid for, if it is the one being asked for.

    A handle is only reusable when it was bought for the same parser, the
    same PDF and the same request -- a changed page selection above all.
    Polling the old job and filing its pages under the new request would
    label one selection with another's provenance.
    """
    path = bundle.work_file(EXTRACTION_JOB)
    if not path.is_file():
        return None
    try:
        job = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as err:
        raise PipelineError(f"unreadable extraction job handle: {err}", stage=STAGE)
    if job.get("parser", PARSER) != PARSER:
        # docling's record of a local extraction it finished: no job is in
        # flight, and this run is switching engines.
        return None
    if not job.get("check_url"):
        raise PipelineError("extraction job handle has no check URL", stage=STAGE)
    same = (
        job.get("parser", PARSER) == PARSER
        and job.get("pdf_sha256") == fingerprint
        and matches_request(job.get("request"), data, page_range)
    )
    if job.get("status") == "complete" and not same:
        # A finished conversion of something else (another PDF, another
        # page selection, another request): nothing is in flight, and this
        # run is asking for a new one.
        return None
    if job.get("pdf_sha256") and job["pdf_sha256"] != fingerprint:
        raise PipelineError(
            "this bundle holds a Datalab job for a different PDF; "
            "use a new output directory",
            stage=STAGE,
        )
    if not matches_request(job.get("request"), data, page_range):
        raise PipelineError(
            "this bundle holds a Datalab job submitted with different "
            "extraction options; use a new output directory",
            stage=STAGE,
        )
    return job


def _submit(bundle, pdf, fingerprint, session, api_key, api_url, data):
    headers = {"X-API-Key": api_key}
    # Written before the request goes out and removed once the handle is on
    # disk. An interrupt, a crash or a killed process inside that window
    # leaves it behind, and the next run finds a submission it cannot
    # account for instead of buying the book again.
    submission = uuid4().hex
    _mark_unknown(
        bundle,
        pdf,
        fingerprint,
        "submission was in flight",
        failed=False,
        submission=submission,
    )
    try:
        with pdf.open("rb") as handle:
            response = session.post(
                api_url,
                headers=headers,
                files={"file": (pdf.name, handle, "application/pdf")},
                data=data,
                timeout=180,
                allow_redirects=False,
            )
    except Exception as err:
        # No answer came back, so the provider may or may not have taken
        # the job -- and may or may not have charged for it.
        _mark_unknown(bundle, pdf, fingerprint, f"{type(err).__name__}: {err}")
        raise PipelineError(SUBMISSION_UNKNOWN, stage=STAGE)

    status = getattr(response, "status_code", 0)
    # 4xx is the provider saying it refused this request: the key is wrong,
    # the options are wrong. Nothing was queued and nothing was charged, so
    # the marker comes off and the failure is final.
    if status in TRANSIENT_CLIENT_STATUSES:
        # A rate rejection did not create a job. A timeout or conflict
        # without explicit non-acceptance could hide a paid submission.
        try:
            body = response.json()
        except ValueError:
            body = None
        if (
            status == 429
            and not (isinstance(body, dict) and body.get("request_check_url"))
        ) or (
            isinstance(body, dict)
            and body.get("success") is False
            and not body.get("request_check_url")
        ):
            _clear_unknown(bundle)
            raise _NotAccepted(
                f"Datalab rejected submission temporarily (HTTP {status})"
            )
        raise PipelineError(SUBMISSION_UNKNOWN, stage=STAGE)
    if status in (401, 403):
        _clear_unknown(bundle)
        raise PipelineError(
            f"Datalab rejected the API key (HTTP {status}): {_body(response)}",
            stage=STAGE,
        )
    if 400 <= status < 500:
        _clear_unknown(bundle)
        raise PipelineError(
            f"Datalab rejected the request (HTTP {status}): {_body(response)}",
            stage=STAGE,
        )
    if status >= 500 or status < 200 or status >= 300:
        # A 5xx is not evidence the job was refused: a gateway can fail
        # after the conversion was accepted behind it. Treated as unknown,
        # which means a person checks the provider before anything is sent
        # a second time.
        _mark_unknown(bundle, pdf, fingerprint, f"HTTP {status}: {_body(response)}")
        raise PipelineError(SUBMISSION_UNKNOWN, stage=STAGE)

    try:
        accepted = response.json()
    except Exception as err:
        _mark_unknown(bundle, pdf, fingerprint, f"unparseable submission reply: {err}")
        raise PipelineError(SUBMISSION_UNKNOWN, stage=STAGE)
    if not isinstance(accepted, dict):
        raise PipelineError(SUBMISSION_UNKNOWN, stage=STAGE)
    check_url = accepted.get("request_check_url")
    if not check_url:
        if accepted and accepted.get("success") is False:
            # A refusal in so many words: nothing was queued.
            _clear_unknown(bundle)
            raise PipelineError(
                f"Datalab refused the conversion: {service_detail(accepted.get('error') or accepted)}",
                stage=STAGE,
            )
        _mark_unknown(
            bundle, pdf, fingerprint, "submission reply carried no request_check_url"
        )
        raise PipelineError(SUBMISSION_UNKNOWN, stage=STAGE)

    job = {
        "submission": submission,
        "parser": "datalab",
        "check_url": check_url,
        "request_id": _request_id(check_url),
        "pdf": str(pdf),
        "pdf_sha256": fingerprint,
        "request": data,
        "submitted_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    # Written before the first poll: an interrupt one line later must still
    # leave something that can be queried instead of resubmitted.
    _write_job(bundle, job)
    _clear_unknown(bundle)
    bundle.set_stage(STAGE, "running", job=job["request_id"])
    print(f"Datalab job {job['request_id'] or public_address(check_url)}")
    return job


def _mark_unknown(bundle, pdf, fingerprint, detail, *, failed=True, submission=None):
    bundle.work.mkdir(parents=True, exist_ok=True)
    with replacement_for(bundle.work_file(SUBMIT_UNKNOWN)) as candidate:
        candidate.write_text(
            json.dumps(
                {
                    "pdf": str(pdf),
                    "pdf_sha256": fingerprint,
                    "detail": service_detail(detail),
                    "submission": submission,
                    "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "message": SUBMISSION_UNKNOWN,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
    if failed:
        bundle.set_stage(STAGE, "failed", reason="submission outcome unknown")


def _clear_unknown(bundle):
    bundle.work_file(SUBMIT_UNKNOWN).unlink(missing_ok=True)


def _write_job(bundle, job):
    bundle.work.mkdir(parents=True, exist_ok=True)
    with replacement_for(bundle.work_file(EXTRACTION_JOB)) as candidate:
        candidate.write_text(json.dumps(job, indent=2) + "\n", encoding="utf-8")


def _request_id(check_url):
    try:
        path = urlparse(check_url).path.rstrip("/")
    except (ValueError, AttributeError):
        return None
    return path.rsplit("/", 1)[-1] if path else None


class _NotAccepted(Exception):
    """Only a confirmed non-submission is safe to send again."""


def _body(response):
    try:
        return service_detail(response.text or "").strip()[:300]
    except Exception:
        return "<no body>"


# -- polling ------------------------------------------------------------
def _origin(url):
    # Use the transport's URL parser. Credentials are scoped to the scheme,
    # host and effective port, not to a string prefix of the submission URL.
    from urllib3.util import parse_url

    try:
        address = parse_url(url)
        if address.scheme in ("http", "https") and address.host:
            port = address.port
            if port is None:
                port = 443 if address.scheme == "https" else 80
            return address.scheme, address.host, port
    except (ValueError, AttributeError):
        pass
    raise PipelineError(DATALAB_POLL_ORIGIN, stage=STAGE)


def _poll(
    session, api_key, job, api_url, *, poll_interval, wait_timeout, sleep, monotonic
):
    headers = {"X-API-Key": api_key}
    deadline = monotonic() + wait_timeout if wait_timeout is not None else None
    check_url = job["check_url"]
    origin = _origin(api_url)
    if _origin(check_url) != origin:
        raise PipelineError(DATALAB_POLL_ORIGIN, stage=STAGE)
    redirects = 0

    def expired():
        return deadline is not None and monotonic() >= deadline

    while not expired():
        response, last = _get(
            session,
            check_url,
            headers=headers,
            timeout=90,
            allow_redirects=False,
            expired=expired,
        )
        if response is None:
            break
        status_code = response.status_code
        if status_code in (301, 302, 303, 307, 308):
            location = response.headers.get("Location")
            if not location or redirects >= 30:
                raise PipelineError(
                    "Invalid Datalab poll redirect; job handle kept.", stage=STAGE
                )
            try:
                check_url = urljoin(check_url, location)
            except ValueError:
                raise PipelineError(DATALAB_POLL_ORIGIN, stage=STAGE) from None
            if _origin(check_url) != origin:
                raise PipelineError(DATALAB_POLL_ORIGIN, stage=STAGE)
            redirects += 1
            continue
        check_url = job["check_url"]
        redirects = 0
        if status_code in (401, 403):
            raise PipelineError(
                f"Datalab rejected the API key while polling (HTTP {status_code})",
                stage=STAGE,
            )
        if 400 <= status_code < 500:
            raise PipelineError(
                f"Datalab job {job.get('request_id')} cannot be read "
                f"(HTTP {status_code}): {_body(response)}",
                stage=STAGE,
            )
        if last is None:
            raise PipelineError(
                f"Unexpected Datalab response (HTTP {status_code})", stage=STAGE
            )
        status = last.get("status")
        if status == "complete":
            if last.get("success") is False:
                raise PipelineError(
                    f"Datalab conversion failed: {service_detail(last.get('error') or last)}",
                    stage=STAGE,
                )
            return last
        if status in FAILED_STATUSES:
            raise PipelineError(
                f"Datalab conversion failed: {service_detail(last.get('error') or last)}",
                stage=STAGE,
            )
        if status not in RUNNING_STATUSES:
            raise PipelineError(
                f"Datalab returned unknown status {service_detail(status)!r}",
                stage=STAGE,
            )
        sleep(poll_interval)
    raise PipelineError(
        f"Datalab job {job.get('request_id') or public_address(job['check_url'])} did not finish "
        f"within {wait_timeout:g}s. The job handle is kept; run extract again to "
        f"resume polling it. Do not resubmit.",
        stage=STAGE,
    )


def _get(session, url, *, expired=None, **kwargs):
    """Read-only requests can be repeated; never log signed URLs."""
    for attempt in request_attempts(unless=(AssertionError, IndexError)):
        if expired and attempt.retry_state.attempt_number > 1 and expired():
            return None, None
        with attempt:
            try:
                response = session.get(url, **kwargs)
            except OSError as error:
                raise RuntimeError(
                    f"Datalab read failed: {type(error).__name__}"
                ) from None
            status = response.status_code
            if status >= 500 or status in TRANSIENT_CLIENT_STATUSES:
                raise RuntimeError(f"Datalab returned HTTP {status}")
            body = None
            if 200 <= status < 300:
                try:
                    body = response.json()
                    if not isinstance(body, dict):
                        raise ValueError
                except ValueError:
                    raise RuntimeError("Unreadable Datalab result") from None
            return response, body


def _with_result_body(session, payload):
    """Follow `result_url` when the poll reply carried no document."""
    if payload.get("markdown"):
        return payload
    result_url = payload.get("result_url")
    if not result_url:
        raise PipelineError("Datalab completed without markdown content", stage=STAGE)
    response, body = _get(session, result_url, timeout=180)
    if not 200 <= response.status_code < 300:
        raise PipelineError(
            f"Cannot download Datalab result (HTTP {response.status_code})", stage=STAGE
        )
    merged = dict(payload)
    merged.update(body)
    if not merged.get("markdown"):
        raise PipelineError("Datalab completed without markdown content", stage=STAGE)
    return merged


# -- writing ------------------------------------------------------------
def _write_extraction(bundle, pdf, payload, job, pandoc, page_range, reason):
    markdown = payload.get("markdown") or ""
    if not markdown.strip():
        raise PipelineError("Datalab returned empty Markdown", stage=STAGE)

    # The whole staging directory goes: a docling extraction's records
    # (`figures.json`, `docling.json`) left there would be read as this
    # bundle's on the next step.
    staging = bundle.work_file("extraction")
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)
    md_path = staging / f"{pdf.stem}.md"
    md_path.write_text(markdown, encoding="utf-8")

    images = payload.get("images") or {}
    written = _write_images(images, staging)
    _verify_links(markdown, staging)

    bundle.drop_limitations(
        (bundle.read_manifest().get("extraction") or {}).get("limitations") or []
    )
    report = import_markdown(
        bundle,
        md_path,
        pandoc=pandoc,
        origin=pdf,
        stage=STAGE,
        kind="pdf",
        reason=reason,
    )

    job = dict(job)
    job["status"] = "complete"
    _write_job(bundle, job)
    # Replaced outright, not merged: a docling extraction's settings and
    # structure fields describe a different engine's run.
    manifest = bundle.read_manifest()
    manifest["extraction"] = {}
    bundle.write_manifest(manifest)
    bundle.update_manifest(
        extraction={
            "provider": PARSER,
            "limitations": [EXTRACTION_UNVERIFIED],
            "request": job.get("request"),
            "request_id": job.get("request_id"),
            "page_range": page_range,
            "page_range_sent": (job.get("request") or {}).get("page_range"),
            "page_numbering": "1-based input, 0-based request",
            "pdf": pdf.name,
            "pdf_sha256": job.get("pdf_sha256"),
            "images_written": written,
            "reported_page_count": payload.get("page_count"),
            "parse_quality_score": payload.get("parse_quality_score"),
            # What the provider said it charged, not an estimate of ours.
            "cost_cents": (payload.get("cost_breakdown") or {}).get("final_cost_cents"),
        }
    )
    bundle.add_limitations([EXTRACTION_UNVERIFIED])
    return report


def _write_images(images, directory):
    written = 0
    for name, data in (images or {}).items():
        destination = contained_path(directory, unquote(str(name)), what="image")
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(_decode(name, data))
        written += 1
    return written


def _decode(name, data):
    if isinstance(data, (bytes, bytearray)):
        return bytes(data)
    if not isinstance(data, str):
        raise PipelineError(
            f"image {name} came back as {type(data).__name__}, not base64",
            stage=STAGE,
        )
    try:
        return base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError) as err:
        raise PipelineError(f"image {name} is not valid base64: {err}", stage=STAGE)


def _verify_links(markdown, directory):
    """Every local image the Markdown names must be a file we just wrote."""
    if REFERENCE_IMAGE.search(markdown):
        raise PipelineError(
            "Datalab returned a reference-style image, which this pipeline does not carry",
            stage=STAGE,
        )
    missing = []
    for match in IMAGE_LINK.finditer(markdown):
        target = match.group(1).strip()
        if target.startswith("<") and target.endswith(">"):
            target = target[1:-1]
        target = target.split(None, 1)[0] if target else ""
        if not target or re.match(r"^[A-Za-z][A-Za-z0-9+.\-]*:", target):
            continue
        path = contained_path(directory, unquote(target.split("#", 1)[0]), what="image")
        if not path.is_file():
            missing.append(target)
    if missing:
        raise PipelineError(
            "Datalab payload lacks linked images: " + ", ".join(sorted(set(missing))),
            stage=STAGE,
        )
