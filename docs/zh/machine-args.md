# 翻译服务

这些路线调用的是翻译服务：送进去文字，拿回译文。其中有些服务在接口背后用的是语言模型，但都不接受本工具的提示词。它们不需要模型，常常也不需要 key。它们也无法回答问题，所以本工具里一切需要问模型的功能，在这些路线上都是关闭的。

## 路线

用 `--api_format` 选择一条。

| `--api_format` | 服务 | key | 目标语言 |
|---|---|---|---|
| `google` | 谷歌翻译的公开网页端点 | 无 | 大多数语言；源语言自动检测 |
| `deepl` | 通过 RapidAPI 上的 [DeepL Translator](https://rapidapi.com/splintPRO/api/dpl-translator) 使用 DeepL | `--key`，或 `BBM_DEEPL_API_KEY` | DeepL 支持的语言；其他语言会以 `DeepL do not support …` 拒绝 |
| `deeplfree` | DeepL 的免费网页端点 | 无 | DeepL 支持的语言 |
| `caiyun` | [彩云小译](https://fanyi.caiyunapp.com) | `--key`，或 `BBM_CAIYUN_API_KEY` | 简体中文、英语、日语；其他语言会以 `Caiyun does not support …` 拒绝 |
| `tencent` | [腾讯交互翻译](https://transmart.qq.com) | 无 | 简体中文或英语；其他语言会以 `Tencent TranSmart does not support …` 拒绝 |
| `customapi` | 你自己的 HTTP 服务 | 无；地址写在 `--api_base` | 取决于你的服务 |

两条 DeepL 路线都会自动检测源语言，除非你用 `--source_lang` 写明。

彩云提供了一个测试 token `3975l6lr5pcbvidl6jl2`，用来试用这条路线；申请自己的 token，请参考[这个教程](https://bobtranslate.com/service/translate/caiyun.html)。

## 命令

=== "谷歌"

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

=== "DeepL 免费版"

    ```bash
    bbook_maker \
      --book_name my_book.epub \
      --api_format deeplfree \
      --language de
    ```

=== "彩云小译"

    ```bash
    bbook_maker \
      --book_name my_book.epub \
      --api_format caiyun \
      --key ${caiyun_key} \
      --language zh-hans
    ```

=== "腾讯交互翻译"

    ```bash
    bbook_maker \
      --book_name my_book.epub \
      --api_format tencent \
      --language zh-hans
    ```

=== "自定义 API"

    ```bash
    bbook_maker \
      --book_name my_book.epub \
      --api_format customapi \
      --api_base https://your.host/translate \
      --language ja
    ```

## 自定义 API 的约定

工具对每个段落向 `--api_base` 发送一个 POST 请求。请求体是一个 JSON 对象，带三个字段：`text`、`source_lang` 和 `target_lang`。请求没有 `Content-Type` 头，所以你的服务要自己把请求体按 JSON 解析。它从 JSON 回复的 `data` 字段读取译文。每个请求连接最多等 10 秒，等回复最多 300 秒；每收到一个回复，工具等待 5 秒。`--source_lang` 就是在这里传给你的服务。

## 这些路线做不到的事

- **没有提示词。** `--prompt` 无处可去；文本是单独发送的。
- **没有上下文。** `--use_context` 的两种模式都会让运行停下：引擎不接受前文，也没有可以保持的对话。
- **引擎本身不做计划分类。** 在 EPUB 上，运行会退回到 `--translate-tags` 的选择（默认 `p`），所以 `<p>` 之外的诗歌或表格不会被翻译。指定一个大模型分类器，引擎翻译的同时这本书也能得到完整的计划：`--classify-model gpt-6-luna`（它读取 `OPENAI_API_KEY`），或提供方条目的 `classify_model`。这在谷歌翻译上端到端跑通过。没有分类器时，`--plan-classify model` 会被拒绝，而 `--plan-classify all` 仍会翻译计划找到的每一个块，不问任何人。见[计划模式](features/plan-mode.md#选择分类器)。
- **没有术语表。** 只有 OpenAI 形式和 Codex 形式的路线会读 `--glossary`；在这里它会被忽略并给出警告。
- 在 `google`、`caiyun` 和 `tencent` 上**不能指定源语言**。`--source_lang` 会被忽略并给出警告；`deepl`、`deeplfree` 和 `customapi`（以及 `qwen` 大模型路线）会发送它。
- **不能换地址。** 这些引擎的地址是固定的，所以除了必须写 `--api_base` 的 `customapi`，在其他引擎上写它都会让运行停下。

其他都能用：`--test`、`--resume`、`--single_translate`，以及[格式](formats/epub.md)各页上的各格式参数。

## 限流

DeepL 免费版会自行在请求之间暂停。[耐心重试](llm-args.md#重试耐心是什么意思)策略适用于每一条路线：限流、超时、服务器错误，或者回复里没有译文，都会重新请求，不限次数。拒绝（408、409、429 以外的 HTTP 4xx）会立即停止运行，并给出服务的原因。
