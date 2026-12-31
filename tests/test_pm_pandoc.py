"""The real writer must not contact a server, even if preflight misses a resource."""

import sys
from pathlib import Path
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from book_maker.pipeline.bundle import Bundle
from book_maker.pipeline.errors import PipelineError
from book_maker.pipeline.epub_export import export_epub
from pipeline_helpers import PNG, pandoc_or_skip


@pytest.fixture
def listener(monkeypatch):
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.end_headers()
            self.wfile.write(PNG)

    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.setenv(name, "127.0.0.1")
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/outside.png", hits
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize(
    "text",
    [
        *[
            f'<table><tr><td><style><{tag} {attribute}="URL" /></style></td></tr></table>'
            for tag in ("video", "audio", "source", "img")
            for attribute in ("src", "poster")
        ],
        "| Picture |\n|---------|\n| ![](URL) |",
        '| Media |\n|---|\n| An inline `<video src="URL" />`{=epub3} example. |',
    ],
)
def test_writer_has_no_network(listener, tmp_path, text):
    url, hits = listener
    bundle = Bundle(tmp_path / "book").create()
    bundle.bilingual_markdown.write_text("# Chapter\n\n" + text.replace("URL", url))
    with pytest.raises(PipelineError, match="could not read a resource"):
        export_epub(bundle, pandoc=pandoc_or_skip(), language="en")
    assert hits == []
    assert not bundle.epub.exists()
