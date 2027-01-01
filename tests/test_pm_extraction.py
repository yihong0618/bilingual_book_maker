import pytest
from test_datalab_adapter import (
    FakeSession,
    FakeResponse,
    accepted,
    completed,
    extract,
    bundle,
    pdf,
    pandoc,
)
from test_docling_adapter import device, text_layer, fake_convert
from pipeline_helpers import write_pdf
from book_maker.pipeline import datalab, docling_parser
from book_maker.pipeline.errors import PipelineError
from book_maker.pipeline.bundle import zero_based_pages


def test_overlap():
    assert zero_based_pages("1-3,2-4") == "0-3"


def test_bounds(bundle, pdf, pandoc):
    write_pdf(pdf)
    session = FakeSession(post=[accepted()], get=[completed()])
    with pytest.raises(PipelineError, match="page"):
        extract(bundle, pdf, session, pandoc, page_range="1-99")
    assert not session.post_calls


@pytest.mark.parametrize("selection,body", [(None, "|"), ("1,3", "|omitted|")])
def test_empty_selection(bundle, pdf, pandoc, device, text_layer, selection, body):
    with pytest.raises(PipelineError) as refusal:
        docling_parser.extract_pdf(
            bundle,
            pdf,
            pandoc=pandoc,
            page_range=selection,
            convert=fake_convert(body.replace("|", docling_parser.PAGE_BREAK)),
        )
    assert refusal.value.detail == docling_parser.EXTRACTION_EMPTY


def test_retries(bundle, pdf, pandoc, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda delay: None)
    result = FakeResponse(
        payload={"status": "complete", "result_url": "https://example.org/result"}
    )
    session = FakeSession(
        post=[accepted()],
        get=[FakeResponse(code) for code in [408, 409, 429]]
        + [result, OSError("dropped"), FakeResponse(503), completed()],
    )
    extract(bundle, pdf, session, pandoc)
    assert len(session.post_calls) == 1 and bundle.source.is_file()


def test_redaction(bundle, pdf, pandoc):
    session = FakeSession(post=[FakeResponse(401, text="dl-test-key")])
    with pytest.raises(PipelineError) as failure:
        extract(bundle, pdf, session, pandoc)
    assert "dl-test-key" not in str(failure.value)
    assert bundle.stage_status("extract") == "failed"


def test_receipt(bundle, pdf, pandoc, monkeypatch):
    session = FakeSession(post=[accepted()], get=[completed()])
    with monkeypatch.context() as patch:

        def stop(*args):
            raise KeyboardInterrupt

        patch.setattr(datalab, "_clear_unknown", stop)
        with pytest.raises(KeyboardInterrupt):
            extract(bundle, pdf, session, pandoc)
    extract(bundle, pdf, session, pandoc)
    assert len(session.post_calls) == 1 and bundle.source.is_file()


def test_rate_limit_before_submission(bundle, pdf, pandoc, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda delay: None)
    session = FakeSession(post=[FakeResponse(429), accepted()], get=[completed()])
    extract(bundle, pdf, session, pandoc)
    assert len(session.post_calls) == 2 and bundle.source.is_file()


@pytest.mark.parametrize("status", [408, 409])
def test_ambiguous_creation(bundle, pdf, pandoc, status):
    session = FakeSession(post=[FakeResponse(status)])
    for _ in range(2):
        with pytest.raises(PipelineError, match="submission|submitted|Datalab"):
            extract(bundle, pdf, session, pandoc)
    assert len(session.post_calls) == 1


def test_overlap_legacy_receipt(bundle, pdf, pandoc):
    import json

    write_pdf(pdf, pages=("A", "B"))
    session = FakeSession(post=[accepted()], get=[completed()])
    bundle.create()
    path = bundle.work_file(datalab.EXTRACTION_JOB)
    path.write_text(
        json.dumps(
            {
                "pdf_sha256": datalab.sha256_file(pdf),
                "check_url": accepted().json()["request_check_url"],
                "request": dict(datalab.REQUEST, page_range="0-1,1"),
                "status": "complete",
            }
        )
    )
    extract(bundle, pdf, session, pandoc, page_range="1-2,2")
    assert not session.post_calls


def test_signed_url_in_vision_failure():
    url = "https://example.org/image?sig=private-query"
    detail = docling_parser._failure_detail(RuntimeError(url), [url])
    assert "private-query" not in detail


def test_poll_deadline_includes_transient_reads(bundle, pdf, pandoc, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _: None)
    clock = iter([0, 0, 2, 3, 4, 5])
    session = FakeSession(post=[accepted()], get=[FakeResponse(503), completed()])
    with pytest.raises(PipelineError, match="resume polling"):
        extract(
            bundle, pdf, session, pandoc, wait_timeout=1, monotonic=lambda: next(clock)
        )
    assert len(session.post_calls) == 1
