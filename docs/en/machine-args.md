# Translation services

These routes call a translation service: text goes in, a translation comes back. Some of these services run a language model behind their API, but none takes a prompt from this tool. They need no model and often no key. They also cannot answer a question, so everything in this tool that asks the model something is off on them.

## The routes

Pick one with `--api_format`.

| `--api_format` | service | key | target languages |
|---|---|---|---|
| `google` | Google Translate's public web endpoint | none | most; the source is detected |
| `deepl` | DeepL through the RapidAPI [DeepL Translator](https://rapidapi.com/splintPRO/api/dpl-translator) | `--key`, or `BBM_DEEPL_API_KEY` | DeepL's list; others are refused with `DeepL do not support …` |
| `deeplfree` | DeepL's free web endpoint | none | DeepL's list |
| `caiyun` | [Caiyun](https://fanyi.caiyunapp.com) | `--key`, or `BBM_CAIYUN_API_KEY` | Simplified Chinese, English, Japanese; others are refused with `Caiyun does not support …` |
| `tencent` | [Tencent TranSmart](https://transmart.qq.com) | none | Simplified Chinese or English; others are refused with `Tencent TranSmart does not support …` |
| `customapi` | your own HTTP service | none; the address goes in `--api_base` | whatever your service does |

Both DeepL routes detect the source language, unless you state it with `--source_lang`.

Caiyun publishes a test token, `3975l6lr5pcbvidl6jl2`, for trying the route; for your own, follow [this tutorial](https://bobtranslate.com/service/translate/caiyun.html).

## Commands

=== "Google"

    ```bash
    bbook_maker \
      --book_name my_book.epub \
      --api_format google \
      --language zh-hant
    ```

=== "DeepL"

    ```bash
    bbook_maker \
      --book_name my_book.epub \
      --api_format deepl \
      --key ${deepl_key} \
      --language ja
    ```

=== "DeepL free"

    ```bash
    bbook_maker \
      --book_name my_book.epub \
      --api_format deeplfree \
      --language de
    ```

=== "Caiyun"

    ```bash
    bbook_maker \
      --book_name my_book.epub \
      --api_format caiyun \
      --key ${caiyun_key} \
      --language zh-hans
    ```

=== "Tencent"

    ```bash
    bbook_maker \
      --book_name my_book.epub \
      --api_format tencent \
      --language zh-hans
    ```

=== "Custom API"

    ```bash
    bbook_maker \
      --book_name my_book.epub \
      --api_format customapi \
      --api_base https://your.host/translate \
      --language ja
    ```

## The custom API contract

The tool sends one POST per paragraph to `--api_base`. The body is a JSON object with three fields: `text`, `source_lang` and `target_lang`. The request has no `Content-Type` header, so parse the body as JSON yourself. It reads the translation from the `data` field of the JSON answer. A request may take 10 seconds to connect and 300 seconds to answer, and the tool waits 5 seconds after each answer. `--source_lang` reaches your service here.

## What these routes cannot do

- **No prompt.** `--prompt` has no place to go; the text is sent alone.
- **No context.** `--use_context` stops the run in both modes: the engine takes no earlier text, and there is no conversation to keep.
- **No plan classification by the engine itself.** On an EPUB the run falls back to the `--translate-tags` selection (`p` by default), so verse or tables outside `<p>` stay untranslated. Name an LLM classifier and the book gets a full plan while the engine translates: `--classify-model gpt-6-luna` (it reads `OPENAI_API_KEY`), or a provider entry's `classify_model`. This was run end to end on Google Translate. Without one, `--plan-classify model` is refused, and `--plan-classify all` still translates every block the plan finds without asking anyone. See [Plan mode](features/plan-mode.md#choosing-the-classifier).
- **No glossary.** `--glossary` is read only by the OpenAI- and Codex-shaped routes; here it is ignored with a warning.
- **No stated source language** on `google`, `caiyun` and `tencent`. `--source_lang` is ignored with a warning; `deepl`, `deeplfree` and `customapi` (and the `qwen` LLM route) send it.
- **No other address.** The engines have a fixed one, so `--api_base` stops the run on all of them except `customapi`, which needs it.

Everything else works: `--test`, `--resume`, `--single_translate`, the per-format flags on the [Formats](formats/epub.md) pages.

## Rate limits

DeepL free pauses between requests on its own. The [patient retry](llm-args.md#retries-what-patient-means) policy applies to every route: a rate limit, a timeout, a server error or an answer without a translation is asked again, with no attempt limit. A refusal (an HTTP 4xx other than 408, 409 or 429) stops the run at once, with the service's reason.
