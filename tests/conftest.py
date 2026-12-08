import pytest
from ebooklib import epub


@pytest.fixture(autouse=True)
def restore_epub_writer():
    # EPUBBookLoader replaces the writer on the class. Later tests need the
    # original writer to serialize their own input chapters as UTF-8 XHTML.
    write_items = epub.EpubWriter._write_items
    yield
    epub.EpubWriter._write_items = write_items
