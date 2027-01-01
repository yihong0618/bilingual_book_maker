"""EbookLib 0.20 adapters scoped to the translation loader."""

import warnings
from urllib.parse import quote

from ebooklib import epub

from .helper import rebase_ncx_srcs


class _RawContentWriter(epub.EpubWriter):
    """Keep chapter heads and root attributes lost by EpubHtml.get_content() (#173)."""

    def _write_opf_manifest(self, root):
        ncx_id = super()._write_opf_manifest(root)
        # The reader decoded these paths for ZIP lookup. Only the OPF uses URIs.
        for item in root.find("manifest"):
            item.set("href", quote(item.get("href")))
        return ncx_id

    def _write_items(self):
        for item in self.book.get_items():
            if isinstance(item, epub.EpubNcx):
                self.out.writestr(
                    "%s/%s" % (self.book.FOLDER_NAME, item.file_name),
                    rebase_ncx_srcs(self._get_ncx(), item.file_name),
                )
            elif isinstance(item, epub.EpubNav):
                # ebooklib regenerates every EpubNav from book.toc by
                # default, which discards translations applied to an
                # imported nav document's content. Imported navs carry
                # non-empty bytes; newly created navs are empty and still
                # need ebooklib's generator.
                self.out.writestr(
                    "%s/%s" % (self.book.FOLDER_NAME, item.file_name),
                    item.content if item.content else self._get_nav(item),
                )
            elif item.manifest:
                self.out.writestr(
                    "%s/%s" % (self.book.FOLDER_NAME, item.file_name), item.content
                )
            else:
                self.out.writestr("%s" % item.file_name, item.content)


def write_epub(name, book, options=None):
    """Mirror ebooklib.write_epub with our writer, including its error policy."""
    writer = _RawContentWriter(name, book, options)
    writer.process()
    try:
        writer.write()
    except OSError:
        warnings.warn(
            "In the future throwing exceptions while writing will be default behavior.",
            stacklevel=2,
        )
        if options and options.get("raise_exceptions"):
            raise
        return False
    return True


class _SpineOnlyReader(epub.EpubReader):
    """Recover the reading order without following a broken NCX reference (#71)."""

    def _load_spine(self):
        spine = self.container.find("{%s}%s" % (epub.NAMESPACES["OPF"], "spine"))

        self.book.spine = [(t.get("idref"), t.get("linear", "yes")) for t in spine]
        self.book.set_direction(spine.get("page-progression-direction", None))


def read_epub(name):
    try:
        return epub.read_epub(name)
    except Exception:
        reader = _SpineOnlyReader(name)
        book = reader.load()
        reader.process()
        return book
