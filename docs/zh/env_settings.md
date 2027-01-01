# 环境变量设置

把凭据写进环境变量，就可以省掉 `--key`。

## API key

`BBM_API_KEY` 对每种格式都有效，所以通常一个变量就够了：

```
export BBM_API_KEY=${your_api_key}
```

没有设置它时，运行会看请求发往哪家厂商自己的地址，再读人们为这家厂商习惯导出的变量：

| 请求发往的地址 | 读取的变量 |
|---|---|
| OpenAI，`api.openai.com` | `OPENAI_API_KEY`、`BBM_OPENAI_API_KEY` |
| Anthropic，`api.anthropic.com` | `ANTHROPIC_API_KEY`、`BBM_CLAUDE_API_KEY` |
| Gemini API（`--api_format gemini`） | `BBM_GOOGLE_GEMINI_KEY`、`GEMINI_API_KEY` |
| DashScope，`dashscope.aliyuncs.com` | `BBM_QWEN_API_KEY`、`DASHSCOPE_API_KEY` |
| Groq，`api.groq.com` | `BBM_GROQ_API_KEY`、`GROQ_API_KEY` |
| xAI，`api.x.ai` | `BBM_XAI_API_KEY`、`XAI_API_KEY` |
| LiteLLM，`localhost:4000` | `BBM_LITELLM_API_KEY`、`LITELLM_MASTER_KEY` |
| OrcaRouter，`api.orcarouter.ai` | `BBM_ORCAROUTER_API_KEY` |
| 彩云（`--api_format caiyun`） | `BBM_CAIYUN_API_KEY` |
| DeepL（`--api_format deepl`） | `BBM_DEEPL_API_KEY` |

起决定作用的是地址，不是格式：网关、Azure 或其他厂商即使说 OpenAI 格式，也绝不会收到 `OPENAI_API_KEY`。这时请用 `--key`、`BBM_API_KEY`，或带 `env_key` 的[提供方条目](#提供方自己的变量)。

`google`、`deeplfree`、`tencent` 和 `customapi` 不需要 key，localhost 上的端点也不需要。如果你的本地服务器要校验 key，也用这三种方式之一传入。LiteLLM 代理在默认地址时（不写 `--api_base`，`--api_format litellm` 就指向那里），设置了上表中的变量就会收到它；代理在别的地址时，请用这三种方式之一。

命令行工具不读 `.env` 文件。请先导出变量，或者在运行前 source 一个被 git 忽略的文件：`set -a; source .env; set +a; bbook_maker ...`

## 端点地址

| 变量 | 是谁的地址 | 发往那里的 key 变量 |
|---|---|---|
| `OPENAI_BASE_URL` | `openai` 格式 | `OPENAI_API_KEY` |
| `ANTHROPIC_BASE_URL` | `anthropic` 格式 | `ANTHROPIC_API_KEY` |
| `GOOGLE_GEMINI_BASE_URL` | `gemini` 格式 | `GEMINI_API_KEY` |

`--api_base` 和提供方条目都没有给出地址时，才会用到它们，运行会打印用的是哪一个：`Using … from OPENAI_BASE_URL.` 同一行的两个变量是一对：设置了地址变量时，key 只发往那个地址，连厂商自己的地址也不发。

## 提供方自己的变量

`--provider NAME` 从工作目录下的 `bbm_providers.json` 读取端点，没有则读 `~/.bbm/providers.json`，再没有则用工具随附的条目。条目里有 `env_key` 时，会先查它指定的变量，再查 `BBM_API_KEY` 和上面的变量——它指明的是正在调用的端点，所以它自己的 key 才是对的。如果 `--api_base` 或 `--api_format` 把请求移到另一个端点，就不会在那里读取条目的变量：随附 `openai` 条目的 `OPENAI_API_KEY` 只属于 OpenAI。文件里只有地址和变量名，从不存放密钥。见[端点、模型与语言](./model_lang.md#命名端点-provider)。`--model orcarouter` 以同样方式读取 `BBM_ORCAROUTER_API_KEY`。

设置 `"env_key_only": true` 后，主端点只查条目的 `env_key`，不再尝试通用密钥。Xindu 的 HTTPS 端点只读取 `XINDU_API_KEY`，即使直接传入 `--api_base https://xindu.xyz/v1` 也一样。切换到其他地址时不会自动使用这把密钥。显式传入的 `--key` 始终优先。

## 分类器变量

[Jev 兼容分类器](providers.md#jev-与-jev-兼容分类器)只为它自己的主机读取 key：

| 变量 | 用于 |
|---|---|
| `JEV_API_KEY`、`TYPESAFE_API_KEY` | typesafe.ai 地址上 TypeSafe 的 Jev |
| `CF_AIG_TOKEN` | gateway.ai.cloudflare.com 上开启认证的 Cloudflare AI Gateway |

通过网关访问时，用 `--classify-key` 或提供方条目的 `classify_env_key` 指定 key。

`BBM_JEV_MIN_CONFIDENCE` 是 0 到 1 之间的数，在不写 `--classify-min-confidence` 时为单次运行设置 Jev 的闸门（两者都有时以参数为准）：低于它的 `skip` 会被翻译。默认是 0.95。不是 0 到 1 之间的数时，运行会停下。

## 旧的各厂商变量

旧式命令暗示了对应路线时，上面的厂商变量同样会被读取——`--model gemini` 会查 `BBM_GOOGLE_GEMINI_KEY`，尽管改写后的命令写的是格式（见[从旧参数迁移](migration.md)）。它们绝不会被用于 `--api_base` 指向其他端点的命令：那种情况下 key 必须与地址相符，所以只能是 `--key` 或 `BBM_API_KEY`。

## 覆盖提示词

```
export BBM_CHATGPTAPI_USER_MSG_TEMPLATE=${your_prompt_template}
export BBM_CHATGPTAPI_SYS_MSG=${your_system_message}
```
