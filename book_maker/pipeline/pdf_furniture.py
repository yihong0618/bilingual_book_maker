"""Evidence of repeated page furniture, from the existing Markdown preflight."""

from collections import Counter, defaultdict

from .messages import EXTRACTION_REPETITION
from .pdf_common import PAGE_MARKER

SHORT_LABEL_CHARS = 64
MIN_LABEL_PAGES = 8
MIN_REPEATED_LINES = 12
EXAMPLES_SHOWN = 3


def _marker(block):
    if block.get("t") == "RawBlock":
        fmt, text = block["c"]
        if fmt == "html":
            return PAGE_MARKER.fullmatch(text.strip())
    return None


def _plain_lines(block):
    # Tables, verse line blocks, lists, headings, figures and code aren't
    # prose labels. Even a bold-only paragraph may be an intended heading.
    if block["t"] not in ("Para", "Plain"):
        return []
    lines = []
    words = []
    for item in block["c"]:
        kind = item["t"]
        if kind == "Str":
            words.append(item["c"])
        elif kind == "Space":
            words.append(" ")
        elif kind in ("SoftBreak", "LineBreak"):
            lines.append("".join(words).strip())
            words = []
        else:
            return []
    return [*lines, "".join(words).strip()]


def repetition_summary(blocks, headings):
    names = {text for _, text, _ in headings}
    levels = Counter(level for level, _, _ in headings)
    edges = defaultdict(set)
    echoes, runs = set(), set()
    page = 1
    previous, streak = None, 0
    for index, block in enumerate(blocks):
        marker = _marker(block)
        if marker:
            page = int(marker.group(1))
        lines = _plain_lines(block)
        if not lines:
            previous, streak = None, 0
            continue
        for line in lines:
            streak = streak + 1 if line == previous else 1
            previous = line
            if streak >= MIN_REPEATED_LINES and 0 < len(line) <= SHORT_LABEL_CHARS:
                runs.add((page, line))
        label = " ".join(lines)
        beside = (index > 0 and _marker(blocks[index - 1])) or (
            index + 1 < len(blocks) and _marker(blocks[index + 1])
        )
        if beside and 0 < len(label) <= SHORT_LABEL_CHARS:
            if label in names:
                echoes.add((page, label))
            if len(lines) == 1:
                edges[label].add(page)

    frequent = {
        label for label, pages in edges.items() if len(pages) >= MIN_LABEL_PAGES
    }
    if not (frequent or echoes or runs):
        return None
    examples = sorted(frequent | {label for _, label in echoes | runs})
    return EXTRACTION_REPETITION.format(
        labels=len(frequent),
        echoes=len(echoes),
        runs=len(runs),
        examples=", ".join(examples[:EXAMPLES_SHOWN]),
        headings=", ".join(f"H{i}: {levels[i]}" for i in range(1, 7)),
    )
