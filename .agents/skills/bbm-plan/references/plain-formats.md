# TXT, SRT and Markdown: one command each

Loaded from SKILL.md when the book is a `.txt`, `.srt` or `.md` file (or a
PDF the user wants as plain text, without `--to-epub`). `ROUTE` and
`CONTEXT` come from `references/route-setup.md`. There is no plan step and
nothing to classify on these formats; `--plan-classify`, `--plan-dry-run`,
`--classify-model` and the other plan and classify flags are ignored with a
warning, so never pass them.

## The recommended command per format

| file | command (add `"${ROUTE[@]}" --language "$LANG"`) | why | user page |
|---|---|---|---|
| `.txt` | `--batch_size 20` | lines are sent in groups; 20 gives the model more context per request and halves the request count. Lower it if the model starts merging or dropping lines | `docs/en/formats/txt.md` |
| `.srt` | `--accumulated_num 400` | consecutive subtitle blocks share one request up to that many characters (capped at 512) | `docs/en/formats/srt.md` |
| `.md` | `"${CONTEXT[@]}" --batch_size 20` (a bilingual `.md`; for an EPUB, `--to-epub` and `references/pdf-route.md`) | the built-in prompt (`system` and `user`, both naming the target language; the same text as `prompt_template.json`, so passing that file changes nothing); the loader keeps the markup itself (code blocks, tables and front matter are never sent, links and inline code are protected); a session keeps names consistent; outside plan mode each request re-reads the history, so a larger `--batch_size` keeps the request count down | `docs/en/formats/md.md` |
| `.pdf`, as text (only when the user asked for txt) | `--batch_size 20` | the old text route: a bilingual `.txt` with no structure, plus an attempted EPUB | `docs/en/formats/pdf.md#the-text-route-no-to-epub` |

```bash
python make_book.py --book_name "$BOOK" "${ROUTE[@]}" --language "$LANG" --batch_size 20 > run.log 2>&1
```

What does not apply, so do not pass it:

- **TXT and SRT carry no context**: bare `--use_context` stops the run;
  `--use_context session`, `--context-compact-at` and `--glossary` are
  ignored with a warning. Only
  Markdown and the PDF text route take the `CONTEXT` array and `--glossary`.
- `--quiet` works on Markdown, TXT and SRT (and EPUB); on the PDF text route
  the run warns. Keep the log redirect either way.
- `--batch-api` (anthropic route, Markdown here; EPUB too): Anthropic's Message
  Batches at half the price, without `CONTEXT` (refused with
  `--use_context`). The run waits for the batch (status every 30 s) and a
  rerun polls it rather than paying again. The rerun needs `--batch-api` too:
  without it the run stops, because the batch may already be paid for. The
  details and its failure
  lines are in `references/pdf-route.md`.
- `--parallel-workers` works on Markdown only (not with a session); TXT and
  SRT stay serial.
- On an SRT book a replaced `user` template must itself say that each
  block's number and timeline come back unchanged, or the answer will not
  parse as SRT; the run warns. Check this when linting the user's prompt.

A run can be tried on the first few lines with `--test --test_num 8`. The
full run is then started without `--resume`, from the beginning. `--resume` is for a run that stopped (a refusal, Ctrl-C, a crash):
TXT, SRT and the legacy PDF route save what was translated, and the same
command with `--resume` added continues it. The saved progress belongs to
that file, batch size, language and prompt, on Markdown also to
`--source_lang` and `--glossary`, on the PDF text route also to `--glossary`;
another model or key may finish it.

## Deliver

Read the output back before handing it over: `<name>_bilingual.txt`,
`<name>_bilingual.srt` or `<name>_bilingual.md` beside the input.

- is the translation in the target language, after each original group?
- SRT: does every block keep its number and timeline, in order?
- Markdown: are code blocks, tables and front matter untouched, and the
  headings still headings?
- any delimiter or JSON residue?

## Failure lines

| symptom | meaning |
|---|---|
| `--use_context session is not supported for txt books; it will be ignored.` (or srt) | these loaders never hand context to the model; drop the flag |
| `--use_context session outside plan mode leaves grouping off, …` | a Markdown session: raise `--batch_size` so fewer requests re-read the history |
| a warning naming `--accumulated_num` on a TXT or Markdown book | not read there; group with `--batch_size` |
| `No saved progress for …; starting from the beginning.` | TXT, SRT and the PDF text route: `--resume` with nothing saved; informational, the run translates everything |
| `Cannot resume from ….temp.bin: invalid checkpoint or different source, settings or batching. …` | Markdown: nothing is saved there, or it was saved for other settings or by version 1.3.4 or older. If the file does not exist, drop `--resume`. If it does, rerun with the original settings (or finish with the older version); moving it aside pays for the whole book again, so tell the user first |
| `The saved progress in … was made for another source, batch size, language or prompt, or by an older version, so it is not used. …` | the file, `--batch_size`, language or prompt changed since the stopped run. Rerun with the original ones to continue; to start over, move the named file aside and drop `--resume`. Tell the user what gets paid again |
| `… cannot be checked against …: it was saved by an older version, or it belongs to another book of the same name. …` | leave that file alone (it may be an EPUB's or a Markdown book's progress); drop `--resume` |
| `--batch / --batch-use do not translate a … book through the OpenAI Batch API. …` | drop the flag; on these formats the book is translated live |

Route-wide lines (schema verdicts, retries, codex) are in
`references/route-setup.md`.
