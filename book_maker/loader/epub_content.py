"""Decode and serialize EPUB chapters consistently across planning and translation."""

import re
from html.parser import HTMLParser

from bs4 import BeautifulSoup
from bs4.dammit import EncodingDetector

# Only the leading XML declaration, never xml-stylesheet or later instructions.
_XML_ENCODING = re.compile(
    rb"""^(?:\xef\xbb\xbf)?\s*<\?xml\s[^>]*?\bencoding\s*=\s*(["'])([^"']*)\1""",
    re.IGNORECASE,
)


class _MetaCharset(HTMLParser):
    """Ignore commented-out declarations, script text and unrelated attributes."""

    encoding = None

    def handle_starttag(self, tag, attrs):
        if tag != "meta" or self.encoding:
            return
        attributes = dict(attrs)
        self.encoding = attributes.get("charset")
        if (
            not self.encoding
            and (attributes.get("http-equiv") or "").lower() == "content-type"
        ):
            self.encoding = EncodingDetector.find_declared_encoding(
                self.get_starttag_text(), is_html=True
            )


def _encodings(content, bom):
    if bom:
        yield bom
    xml = _XML_ENCODING.match(content)
    if xml:
        yield xml[2].decode("ascii", "replace")
    # Scan only through a possible charset tag. Latin-1 preserves bytes
    # one-to-one while we read the ASCII markup, not the chapter text.
    parser = _MetaCharset()
    start = 0
    for candidate in re.finditer(rb"charset\s*=[^>]*>", content, re.IGNORECASE):
        parser.feed(content[start : candidate.end()].decode("latin-1"))
        if parser.encoding:
            yield parser.encoding
            break
        start = candidate.end()
    yield "utf-8"


def parse_chapter(content):
    """Prefer declared encodings, then strict UTF-8, to a statistical guess."""
    if isinstance(content, bytes):
        data, bom = EncodingDetector.strip_byte_order_mark(content)
        for encoding in _encodings(data, bom):
            try:
                content = data.decode(encoding)
            except (LookupError, ValueError):
                continue
            break
        # If none worked, leave the original bytes to BeautifulSoup.
    return BeautifulSoup(content, "html.parser")


def serialize_chapter(soup):
    """BeautifulSoup updates HTML charsets but copies XML declarations verbatim."""
    content = soup.encode(encoding="utf-8")
    xml = _XML_ENCODING.match(content)
    if xml:
        content = content[: xml.start(2)] + b"utf-8" + content[xml.end(2) :]
    return content
