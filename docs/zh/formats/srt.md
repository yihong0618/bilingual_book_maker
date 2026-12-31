# SRT

字幕逐块翻译。每一块都保留它的序号和时间轴。

## 文件是怎样读取的

- 文件在空行处切分成块。一块由一个序号、一条时间轴和一行或多行文字组成。序号或时间轴格式不对的块会让运行在翻译任何内容之前停下。
- 默认每一块单独发一个请求。`--accumulated_num N` 把相邻的块放进同一个请求，最多 `N` 个字符（上限 512）。
- 加载器自带的提示词会告诉模型不要动每一块的序号和时间轴。如果你用 `--prompt` 替换了 `user` 模板，也要在你的模板里写明这一点，否则回答无法按 SRT 解析。运行时会就此给出警告。

## 你会得到什么

- 输入文件旁边的 `<name>_bilingual.srt`。每一块都保留序号和时间轴，原文后面紧跟译文。使用 `--single_translate` 时只有译文。
- 按 Ctrl+C 或出错时：`<name>_bilingual_temp.srt` 和一个检查点。用 `--resume` 重跑。检查点属于这个文件、`--accumulated_num`、语言和提示词：为另一组设置保存的进度会被拒绝，换一个模型或 key 则可以接着翻完。

## 推荐命令

```bash
bbook_maker \
  --book_name test_books/Lex_Fridman_episode_322.srt \
  --language zh-hans \
  --accumulated_num 400
```

## 适用的参数

### 路线与运行

这些参数在所有格式上的作用都一样。

| 参数 | 作用 |
|---|---|
| `--book_name PATH` | 要翻译的文件。扩展名决定格式。 |
| `-m`, `--model MODEL` | 模型 ID，按端点自己的写法原样填写。openai 格式下默认 `gpt-6-luna`。 |
| `--key KEY` | API key；用逗号分隔的多个 key 会轮流使用。不写时先读 `BBM_API_KEY`，再读请求所发往的厂商自己地址的变量。见 [API key](../env_settings.md#api-key)。 |
| `--api_base URL` | 端点地址。默认是该格式的官方地址。 |
| `--api_format FORMAT` | 端点使用的 API，或者一个翻译服务。不写时根据 `--api_base` 推断。 |
| `--provider NAME` | `bbm_providers.json` 中的一个具名端点。 |
| `--model_list IDS` | 轮流使用的多个模型。与 `--use_context session` 同用时会被拒绝。 |
| `--language LANGUAGE` | 目标语言：一个标签、一个名称，或 `TAG:NAME`。默认 `zh-hans`。 |
| `--source_lang LANGUAGE` | 明确给出源语言。会写进每一个大模型提示词；在 `qwen`、`deepl`、`deeplfree` 和 `customapi` 上作为一个字段发送。 |
| `--prompt VALUE_OR_FILE` | 自定义提示词：`user` 模板（必须包含 `{text}`）、`system`、`style`。 |
| `--temperature FLOAT` | 采样温度，用于接受这一参数的格式。 |
| `--no-thinking` | 要求模型回答之前不做推理。在 OpenAI 形式的路线上，这个字段会自动协商；anthropic 上协商的是 `thinking` 的值（先 `disabled`，再 `between_tools`，最后不带）；codex 上会被拒绝。 |
| `--extra_body JSON` | openai 和 anthropic 路线上额外的请求体字段。 |
| `--extra_headers JSON` | openai 和 anthropic 路线上额外的 HTTP 头。 |
| `--interval SECONDS` | 请求之间的间隔。只有 gemini 格式使用它。 |
| `-p`, `--proxy URL` | 本次运行使用的 HTTP 代理。 |
| `--test` | 只翻译开头的若干条字幕。测试有自己的进度，与完整运行的进度分开。 |
| `--test_num N` | 配合 `--test`：翻译多少条字幕（默认 10）。 |
| `--resume` | 从检查点继续一次中断的运行。 |
| `--single_translate` | 只写出译文，不带原文。 |
| `--quiet` | 不显示进度条；报告和错误照常打印。 |

### SRT 参数

| 参数 | 作用 |
|---|---|
| `--accumulated_num N` | 一个请求发送的字幕块字符数（SRT 上限为 512）。 |

## 不适用于这种格式的参数

- `--batch_size`：SRT 加载器不读它；用 `--accumulated_num` 分组。
- `--use_context`：SRT 加载器从不把上下文交给模型。不带值或 `window` 会让运行停止：`--use_context window is unavailable: …`。`session` 会被忽略，运行时打印 `--use_context session is not supported for srt books; it will be ignored.`
- `--context_paragraph_limit`、`--context-compact-at`、`--no-context-compact`：上下文参数；这里没有东西读取它们。
- `--glossary`、`--glossary-auto`：只有 EPUB、Markdown 和 PDF 加载器会转发它们；运行时会给出警告。
- `--max-batch-units`、`--plan-classify`、`--plan-dry-run`、`--plan-min-coverage`、`--poetry-group-size`：计划模式只用于 EPUB。
- `--classify-model`、`--classify-base-url`、`--classify-key`（以及旧名称 `--plan-classify-model`）：这种格式上暂时没有任何东西做分类。运行时会警告该参数被忽略。
- `--translate-tags`、`--exclude-translate-tags`、`--allow_navigable_strings`：EPUB 标记选择器；运行时会给出警告。
- `--only_filelist`、`--exclude_filelist`：EPUB 内部文件；忽略。
- `--block_size`、`--sentence_mode`：仅用于 EPUB；忽略。
- `--parallel-workers`：SRT 的运行保持串行；运行时会给出警告。
- `--translation_style`、`--translation_color`：字幕没有样式；运行时会给出警告。
- `--no_disclosure`、`--translation-metadata`：输出不带署名行，也不带元数据文件；运行时会给出警告。
- `--retranslate`：仅用于 EPUB；会被拒绝。
- `--batch`、`--batch-use`、`--batch-api`：SRT 加载器没有实现批量 API；会被拒绝。
- `--to-epub`、`--pdf-parser`、`--pdf-ocr`、`--ocr-replace-layer`、`--ocr-engine`、`--ocr-lang`、`--device`、`--pages`、`--no-formula-images`、`--pdf-image-dpi`、`--no-zh-punctuation`、`--pdf_layout`、`--img-model`、`--img-base-url`、`--img-key`：仅用于 PDF（`--to-epub` 和 `--no-zh-punctuation` 也可用于 Markdown 文件）。在这种格式上，`--to-epub` 会让运行停止；其余的会给出警告或不起作用（三个图像参数：运行时会警告只有 PDF 路线有图像这一步）。
