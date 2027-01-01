# Environment Settings

You can write credentials into the environment to skip `--key`.

## API key

`BBM_API_KEY` covers every format, so one variable is usually enough:

```
export BBM_API_KEY=${your_api_key}
```

If it is not set, the run looks at the variable people already export for
the vendor whose own address it calls:

| Address called | Variables read |
|---|---|
| OpenAI, `api.openai.com` | `OPENAI_API_KEY`, `BBM_OPENAI_API_KEY` |
| Anthropic, `api.anthropic.com` | `ANTHROPIC_API_KEY`, `BBM_CLAUDE_API_KEY` |
| the Gemini API (`--api_format gemini`) | `BBM_GOOGLE_GEMINI_KEY`, `GEMINI_API_KEY` |
| DashScope, `dashscope.aliyuncs.com` | `BBM_QWEN_API_KEY`, `DASHSCOPE_API_KEY` |
| Groq, `api.groq.com` | `BBM_GROQ_API_KEY`, `GROQ_API_KEY` |
| xAI, `api.x.ai` | `BBM_XAI_API_KEY`, `XAI_API_KEY` |
| LiteLLM, `localhost:4000` | `BBM_LITELLM_API_KEY`, `LITELLM_MASTER_KEY` |
| OrcaRouter, `api.orcarouter.ai` | `BBM_ORCAROUTER_API_KEY` |
| Caiyun (`--api_format caiyun`) | `BBM_CAIYUN_API_KEY` |
| DeepL (`--api_format deepl`) | `BBM_DEEPL_API_KEY` |

The address decides, not the format: `OPENAI_API_KEY` is never sent to a
gateway, Azure or another vendor that speaks the OpenAI format. There, use
`--key`, `BBM_API_KEY` or a [provider entry](#a-providers-own-variable) with
an `env_key`.

`google`, `deeplfree`, `tencent` and `customapi` need no key, and neither
does an endpoint on localhost. If your local server checks a key, pass it in
one of the same three ways. A LiteLLM proxy at its default address, where
`--api_format litellm` points unless `--api_base` says otherwise, gets the
key of the table when one is set; a proxy at another address needs one of
the three.

The CLI does not read `.env` files. Export the variables first, or source a
git-ignored file before running: `set -a; source .env; set +a; bbook_maker ...`

## Endpoint address

| Variable | Address of | Key variable sent there |
|---|---|---|
| `OPENAI_BASE_URL` | the `openai` format | `OPENAI_API_KEY` |
| `ANTHROPIC_BASE_URL` | the `anthropic` format | `ANTHROPIC_API_KEY` |
| `GOOGLE_GEMINI_BASE_URL` | the `gemini` format | `GEMINI_API_KEY` |

Each is used when neither `--api_base` nor a provider entry gives an address,
and the run prints which one it took: `Using … from OPENAI_BASE_URL.` The two
variables of a row belong together: while the address variable is set, the key
goes to that address only, not even to the vendor's own.

## A provider's own variable

`--provider NAME` reads the endpoint from `bbm_providers.json` in the working
directory, else `~/.bbm/providers.json`, else the entries shipped with the
tool. When that entry has an `env_key`,
the named variable is consulted for the key ahead of `BBM_API_KEY` and the
variables above — it names the endpoint being called, so its own key is the
right one. If `--api_base` or `--api_format` moves the run to another
endpoint, the entry's variable is not read there: the shipped `openai`
entry's `OPENAI_API_KEY` stays with OpenAI. The file holds the address and the variable name, never a secret.
See [Endpoints, models and languages](./model_lang.md#named-endpoints-provider).
`--model orcarouter` reads `BBM_ORCAROUTER_API_KEY` the same way.

Set `"env_key_only": true` to skip fallback variables for the entry's main endpoint. Xindu's HTTPS endpoint reads only `XINDU_API_KEY`, even with a manually supplied `--api_base https://xindu.xyz/v1`. Changing the destination never carries that variable to another service. An explicit `--key` still wins.

## Classifier variables

A [Jev-compatible classifier](providers.md#jev-and-jev-compatible-classifiers) reads its key only for its own host:

| variable | read for |
|---|---|
| `JEV_API_KEY`, `TYPESAFE_API_KEY` | TypeSafe's Jev at a typesafe.ai address |
| `CF_AIG_TOKEN` | an authenticated Cloudflare AI Gateway at gateway.ai.cloudflare.com |

Through a gateway, name the key with `--classify-key` or a provider entry's `classify_env_key`.

`BBM_JEV_MIN_CONFIDENCE`, a number from 0 to 1, sets Jev's gate for a run without `--classify-min-confidence` (the flag wins): a `skip` below it is translated. The default is 0.95. A value that is not a number from 0 to 1 stops the run.

## Old per-vendor variables

The vendor variables above are also read when an old-style command
implies that route — `--model gemini` consults `BBM_GOOGLE_GEMINI_KEY` even
though the rewritten command names the format (see [Migrating from the old
flags](migration.md)). They are never consulted for a command whose
`--api_base` names some other endpoint: there the key must match the address,
so it is `--key` or `BBM_API_KEY`.

## Prompt overrides

```
export BBM_CHATGPTAPI_USER_MSG_TEMPLATE=${your_prompt_template}
export BBM_CHATGPTAPI_SYS_MSG=${your_system_message}
```
