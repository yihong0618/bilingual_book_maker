# Markdown

A Markdown file is translated prose block by prose block. Code, tables and front matter are kept as they are.

## How the file is read

- YAML front matter, fenced code blocks, tables and lines that carry no prose are passed through untranslated.
- Headings and paragraphs are translation blocks.
- Blocks are sent in batches of `--batch_size` (default 10), and a batch also stops at about 2000 characters. The heading path above a batch goes with it as a breadcrumb, so the model knows which section it is in.
- `--use_context` works here, in both window and session mode.

This is also the loader behind [PDF to bilingual EPUB](../features/pdf-to-epub.md): a PDF is first turned into Markdown, then translated here.

## What you get

- `<name>_bilingual.md` beside the input: each block followed by its translation, with a blank line between them. With `--single_translate`, the translation only. With `--to-epub`, a bilingual EPUB instead, built as for a PDF: [PDF to bilingual EPUB](../features/pdf-to-epub.md).
- On a session run, `<name>.md_handoff.md` with the latest handoff report.
- On Ctrl+C or an error: `<name>_bilingual_temp.txt` and a checkpoint, `.<name>.md.temp.bin`. Rerun with `--resume`. The checkpoint belongs to this file, `--batch_size`, the language, `--source_lang`, the prompt and the `--glossary`: progress saved for another one is refused and kept, and another model or key may finish it. Progress saved by version 1.3.4 or older does not record these, so it is refused too: finish it with that version, or run without `--resume` to start over.

## Recommended command

```bash
bbook_maker \
  --book_name my_doc.md \
  --language zh-hans \
  --use_context session \
  --batch_size 20
```

The built-in prompt (the text of `prompt_template.json`) is the recommended one: a `system` and a `user` message, both naming the target language. The loader keeps the markup itself: code blocks, tables and front matter are never sent, and links and inline code are protected before a request. There is no plan mode for Markdown, so in session mode every request re-reads the history. Raise `--batch_size` to send fewer, larger requests.

## Flags that apply

### Route and run

These work the same on every format.

| flag | what it does |
|---|---|
| `--book_name PATH` | The file to translate. The extension picks the format. |
| `-m`, `--model MODEL` | The model id, exactly as the endpoint names it. Default `gpt-6-luna` on the openai format. |
| `--key KEY` | API key; several comma-separated keys rotate. Without it: `BBM_API_KEY`, then the variable of the vendor whose own address is called. See [API key](../env_settings.md#api-key). |
| `--api_base URL` | The endpoint. Defaults to the format's official host. |
| `--api_format FORMAT` | The API the endpoint speaks, or a translation service. Inferred from `--api_base` when left out. |
| `--provider NAME` | A named endpoint from `bbm_providers.json`. |
| `--model_list IDS` | Several models to rotate across. Refused with `--use_context session`. |
| `--language LANGUAGE` | Target language: a tag, a name, or `TAG:NAME`. Default `zh-hans`. |
| `--source_lang LANGUAGE` | Source language, stated. Reaches every LLM prompt; sent as a field on `qwen`, `deepl`, `deeplfree` and `customapi`. |
| `--prompt VALUE_OR_FILE` | Custom prompt: `user` template (must contain `{text}`), `system`, `style`. |
| `--temperature FLOAT` | Sampling temperature, on the formats that take one. |
| `--no-thinking` | Ask the model not to reason before answering. The field is negotiated on the OpenAI-shaped routes, and the `thinking` value on anthropic (`disabled`, then `between_tools`, then none); refused on codex. |
| `--extra_body JSON` | Extra request-body fields on the openai and anthropic routes. |
| `--extra_headers JSON` | Extra HTTP headers on the openai and anthropic routes. |
| `--interval SECONDS` | Pause between requests. Only the gemini format uses it. |
| `-p`, `--proxy URL` | HTTP proxy for the run. |
| `--test` | Translate only the first paragraphs. |
| `--test_num N` | How many, with `--test` (default 10). |
| `--resume` | Continue an interrupted run from its checkpoint. |
| `--single_translate` | Write the translation only, without the original. |
| `--batch-api` | Anthropic's Message Batches API at half the price (anthropic format; not with `--use_context`). One run submits every request as one batch, waits for it and writes the book; an interrupted run resumes the same batch. Resume it with `--batch-api` again: without the flag the run stops, because the batch may already be paid for. |
| `--quiet` | No progress bar and no echo of each translated block. |

### Markdown flags

| flag | what it does |
|---|---|
| `--batch_size N` | Prose blocks sent in one request (default 10; a batch also stops at about 2000 characters). |
| `--use_context [window\|session]` | Carry earlier paragraphs: bare or `window` re-sends a few pairs; `session` keeps one history. |
| `--context_paragraph_limit N` | Window mode: how many pairs to re-send. |
| `--context-compact-at N` | Session mode: compact at this many estimated tokens (default 8192, minimum 1500). |
| `--no-context-compact` | Session mode: roll over without a handoff report. |
| `--glossary FILE` | `term -> translation` pins (openai-shaped and codex routes). `--terminology` is the same flag. |
| `--glossary-auto on\|off` | Keep the renderings a session's handoff reports establish. Off unless asked for. |
| `--parallel-workers N` | Translate several batches or sections at once. Refused with a session and on codex. |

## Not for this format

- `--accumulated_num`: not read by the Markdown loader; the run warns and points at `--batch_size`. Outside plan mode a session re-reads its history on every request, so a larger `--batch_size` keeps the request count down.
- `--max-batch-units`, `--plan-classify`, `--plan-dry-run`, `--plan-min-coverage`, `--poetry-group-size`: plan mode is EPUB only.
- `--classify-model`, `--classify-base-url`, `--classify-key` (and `--plan-classify-model`, the old name): nothing classifies on this format yet. The run warns that the flag is ignored.
- `--exclude-translate-tags`: accepted without a warning, but the Markdown loader does not read it.
- `--translate-tags`, `--allow_navigable_strings`: EPUB markup selectors; the run warns.
- `--only_filelist`, `--exclude_filelist`: EPUB internal files; ignored.
- `--block_size`, `--sentence_mode`: EPUB only; ignored.
- `--translation_style`, `--translation_color`: Markdown carries no style; the run warns.
- `--no_disclosure`, `--translation-metadata`: the output carries no credit line and no metadata file; the run warns.
- `--retranslate`: EPUB only; refused.
- `--batch`, `--batch-use`: the Markdown loader does not implement the Batch API; refused.
- `--pdf-parser`, `--pdf-ocr`, `--ocr-replace-layer`, `--ocr-engine`, `--ocr-lang`, `--device`, `--pages`, `--no-formula-images`, `--pdf-image-dpi`, `--img-model`, `--img-base-url`, `--img-key`, `--pdf_layout`: PDF only. With `--to-epub` most of them stop the run (`… apply only to PDF input.`); without it they warn or do nothing (the three image flags: the run warns that only the PDF route has an image step).
- `--no-zh-punctuation`: read with `--to-epub` only; without it the run warns.
