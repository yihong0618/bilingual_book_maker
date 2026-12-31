"""Run with the wheel's Python, outside the checkout, with no PYTHONPATH."""

from importlib.metadata import metadata
from pathlib import Path
from shutil import which
import subprocess
import sys
import tempfile
from zipfile import ZipFile

from book_maker import cli
from book_maker.pipeline import cli as pipeline
from book_maker.pipeline.bundle import Bundle
from book_maker.translator import FORMAT_DICT
from pipeline_helpers import FakeTranslator


def main():
    assert Path(cli.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
    assert "pdf" in metadata("bbook-maker").get_all("Provides-Extra")
    for module in ("book_maker", "book_maker.pipeline"):
        subprocess.run(
            [sys.executable, "-m", module, "--help"],
            check=True,
            stdout=subprocess.DEVNULL,
        )

    # No project file, no credentials, no requests.
    route = cli.resolve_run_endpoint(cli.parse_args(["--provider", "siliconflow"]))
    assert route.api_base == "https://api.siliconflow.cn/v1"

    FORMAT_DICT["faketest"] = FakeTranslator
    flags = ["--api_format", "faketest"]
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        book = root / "passage.txt"
        book.write_text("One saved passage.\n", encoding="utf-8")
        cli.main(["--book_name", str(book), *flags])
        assert "译:One saved passage." in (root / "passage_bilingual.txt").read_text(
            "utf-8"
        )

        if not which("pandoc"):
            raise SystemExit("Pandoc is required to smoke the installed exporter.")
        source = root / "book.md"
        source.write_text("# Chapter One\n\nA saved passage.\n", encoding="utf-8")
        bundle = Bundle(root / "book bundle")
        assert pipeline.main(["import", str(source), "--output", str(bundle.root)]) == 0
        assert pipeline.main(["translate", str(bundle.root), "--", *flags]) == 0
        subprocess.run(
            [sys.executable, "-m", "book_maker.pipeline", "export", str(bundle.root)],
            check=True,
        )
        with ZipFile(bundle.epub) as epub:
            from bs4 import BeautifulSoup

            pages = [
                BeautifulSoup(epub.read(name), "xml")
                for name in epub.namelist()
                if name.endswith(".xhtml")
            ]
            assert any(
                "译：A saved passage." in block.get_text()
                for page in pages
                for block in page.select(".bbm-translation")
            ), "no translated passage in the EPUB"
        print("Installed wheel exported the translated bundle.")


if __name__ == "__main__":
    main()
