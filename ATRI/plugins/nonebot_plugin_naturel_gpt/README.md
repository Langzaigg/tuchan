<div align="center">

# 🐰 Naturel GPT

**基于 NoneBot2 + OneBot v11 的群聊人格聊天插件**

流式响应 · 多模态图片 · 原生工具调用 · 动态人格 · 智能上下文

</div>

---

## 🗺️ 快速导航

- [✨ 核心亮点](#-核心亮点)
- [🚀 快速开始](#-快速开始)
- [📖 详细说明](#-详细说明)
- [🗃️ 数据与迁移](#-数据与迁移)

---

## ✨ 核心亮点

| 特性 | 说明 |
|------|------|
| 🖼️ 多模态群聊 | 支持 OneBot v11 图片与 GIF；默认向各视觉模型提供自适应时序拼图，内置缓存与上下文图片门控。 |
| 🛠️ 原生工具调用 | 使用 OpenAI-compatible Tool Calling，内置搜索、网页抓取、Pixiv、Bangumi 等工具，可通过 `LLM_DISABLED_TOOLS` 按需禁用。 |
| 🎭 动态人格系统 | 人格从 `config/personas/` 热加载，支持 `.md` 单文件和 skill 文件夹两种格式，运行时可切换。 |
| 🧠 智能上下文管理 | per-turn 触发者印象、非触发消息缓冲、上下文压缩摘要、按完整轮次裁剪、孤立消息清理，兼顾长对话连贯性与 prompt 稳定性。 |
| ⚙️ 多 OpenAI 配置 | 支持 `OPENAI_PROFILES` 多 profile，每个会话可独立切换 active_profile，单 profile 可设置模型专用 `extra_prompt` 调优。 |
| ⚡ 流式分段发送 | 边生成边按双换行分段发送，自动过滤 Markdown，更像真实群聊。 |
| 📝 调试与可观测性 | 每次 LLM 请求、摘要任务、错误路径都会保存结构化日志到 `data/naturel_gpt/logs/`，方便排查。 |

> 💡 设计目标：在维持长对话连贯性的同时，让 prompt 前缀尽量稳定、避免重复注入和旧信息残留，从而提升缓存命中率并降低 token 浪费。

---

## 🚀 快速开始

### 环境要求

- Python 3.10+
- 已部署 NoneBot2 框架
- 已配置 OneBot v11 适配器

### 安装依赖

```bash
pip install httpx playwright tiktoken
```

若使用 `browse_url` 浏览器抓取工具，还需要安装 Chromium：

```bash
playwright install chromium
```

### 部署方式

- 直接运行本仓库作为 NoneBot 项目（`main.py` 为入口）。
- 或将 `nonebot_plugin_naturel_gpt/` 目录复制到你的 NoneBot 项目的 `plugins/` 目录下，确保依赖和配置路径正确。

### 配置文件

1. 在 NoneBot 全局配置中指定插件配置文件路径：

```yaml
ng_config_path: config/naturel_gpt_config.yml
ng_dev_mode: false
```

2. 创建 `config/naturel_gpt_config.yml`，至少包含：

```yaml
OPENAI_API_KEYS:
  - sk-xxx
OPENAI_BASE_URL: https://api.openai.com/v1
OPENAI_PROXY_SERVER: ''
OPENAI_TIMEOUT: 60
CHAT_MODEL: gpt-4o
CHAT_MODEL_MINI: gpt-4o-mini
CHAT_TEMPERATURE: 0.4
REPLY_MAX_TOKENS: 1024
CHAT_MAX_SUMMARY_TOKENS: 800
```

- `CHAT_MODEL`：正常聊天模型。
- `CHAT_MODEL_MINI`：摘要和印象总结模型。
- `OPENAI_BASE_URL`：支持任意 OpenAI-compatible API。
- 更多配置项见下文“基础配置”。

3. 把人格文件放到 `config/personas/`。

4. 启动 NoneBot，群里 @ 机器人或私聊发送任意消息即可开始对话。

---

## 📖 详细说明

### 📂 目录结构

插件代码：

```text
ATRI/plugins/nonebot_plugin_naturel_gpt/
```

运行配置：

```text
config/naturel_gpt_config.yml
config/personas/
```

ATRI 配置了多接入点时，新会话以该接入点的 `nickname` 优先匹配同名人格，找不到再使用 `DEFAULT_PERSONA`。会话和统计保存在该接入点的 `NG_DATA_PATH/archives/<昵称>/`。在本文件显式填写 `nickname: ["兔酱"]` 会覆盖 Bot 昵称并使用默认 `NG_DATA_PATH` 存档，重启生效。画图记录、NAS 同步数据和主配置旁的 `personas/` 可跨接入点共用。详见[多接入点配置](../../../README.md#多接入点与-qq-官方机器人)。

运行数据：

```text
data/naturel_gpt/
```

工具目录：

```text
ATRI/plugins/nonebot_plugin_naturel_gpt/llm_tool_plugins/
```

每个工具单独封装在一个 Python 文件中，由 `llm_tools.py` 统一注册和调度。启动时可通过 `LLM_DISABLED_TOOLS` 列表跳过指定工具。

### ⚙️ 基础配置

大模型基础配置示例：

```yaml
OPENAI_API_KEYS:
  - sk-xxx
OPENAI_BASE_URL: https://api.openai.com/v1
OPENAI_PROXY_SERVER: ''
OPENAI_TIMEOUT: 60
CHAT_MODEL: gpt-4o
CHAT_MODEL_MINI: gpt-4o-mini
CHAT_TEMPERATURE: 0.4
REPLY_MAX_TOKENS: 1024
CHAT_MAX_SUMMARY_TOKENS: 800
```

说明：

- `CHAT_MODEL`：用于正常聊天。
- `CHAT_MODEL_MINI`：用于摘要和用户印象总结。
- `OPENAI_BASE_URL`：支持任意 OpenAI-compatible API。

### 🔀 多 OpenAI 配置（可选）

插件支持多组配置，通过 `OPENAI_PROFILES` 管理。每个 profile 是一份完整的模型配置，另有 `default` 指针指定默认用哪一份：

```yaml
OPENAI_PROFILES:
  default: ds            # 默认指针：值是下面某个 profile 的名字，改这里即换默认模型
  ds:
    api_keys:
      - sk-xxx
    base_url: https://api.openai.com/v1
    model: gpt-4o
    model_mini: gpt-4o-mini
    extra_prompt: ''
  kimi:
    api_keys:
      - sk-yyy
    base_url: https://api.moonshot.cn/v1
    model: kimi-k2
    extra_prompt: '你是 Kimi，请保持简洁。'
```

- `default`（`OPENAI_PROFILES` 内的指针键）：值为 profile 名，指向默认使用的模型配置。它不是模型配置本身，`rg model` 列表与切换都不会把它当成可选配置。
- 每个会话可独立设置 active_profile，运行时自动切换。**全局默认只由配置文件的 `default` 指针决定**：`rg model <名字>` 只改当前会话（回复里也会提示这点），自动跟随（`apply_profile`）同样不改指针。
- 配置解析顺序：会话自选 → `default` 指针 → 旧字段 `OPENAI_ACTIVE_PROFILE` → 第一个 profile。指针指向的名字不存在时自动往后回落。
- 旧字段 `OPENAI_ACTIVE_PROFILE` 保留兼容（仅回落用），新配置写 `default` 指针即可。
- `api_keys`：一个 profile 可填多个 key，**恒定优先使用第一个**。只有出现 key 自身的问题（401/403 鉴权失败、402 额度耗尽、429 限流）才顺延到下一个 key，并把失败的 key 冷却 5 分钟；冷却到期自动回到第一个 key。参数错误、超时等与 key 无关的错误不会换 key。
- `extra_prompt`：模型专用追加提示词，会注入到 System 2 末尾，用于特定模型调优。
- `reasoning_effort`：可选，主对话的思考强度（`low` / `medium` / `high` / `max`），不配则请求里完全不传；摘要/印象用 `reasoning_effort_mini` 单独配置，二者互不带跑。
- `chinese_reasoning`：`true` 时在主对话系统提示中要求内部分析、推理和自我检查全程使用中文（默认 `false`）；最终回复仍跟随用户与角色所需的语言，摘要/印象及 `model_mini` 不受影响。
- `gif_mode`：动图输入方式，可选 `auto`（默认）、`video`、`contact_sheet`、`first_frame`。`auto` 对所有视觉模型统一使用时序拼图；`video` 只用于已确认兼容 `video_url` 的端点。
- `no_think`：`true` 时在响应规则中注入 `/no_think` 指令，用于显式关闭模型思考（默认 `false`）。
- `keep_reasoning`：`true` 时跨轮持久化历史中的 `reasoning_content` 随请求发送（默认 `false`，provider 400 拒绝时自动剥离重试一次）；同一轮工具循环内的思考链始终保留。
- `think_leak_retry`：`true` 时启用**思考泄漏重试**（默认 `false`）。判定：本轮**没有收到 `reasoning_content`**，正文却超过 `think_leak_retry_chars`（默认 100 字）——带工具的回复轮/中间轮最容易出现这种情况，故不区分是否带 `tool_calls`。命中后本轮文本压住不发、**原样重发一次请求**（不改 `messages`、不加提示，保住前缀缓存），重试结果直接按正常路径输出、不做额外处理。中途收到 `reasoning_content` 立即判定正常并放行，不影响流式延迟。`no_think: true` 的 profile 与摘要/印象后台任务不参与。
- `think_leak_retry_chars`：上述判定的正文字数阈值，默认 `100`。
- 旧版扁平键（如 `OPENAI_API_KEYS`、`CHAT_MODEL`）会自动迁移为 `main` profile，并生成 `default: main` 指针。

### ⚡ 流式响应

```yaml
LLM_ENABLE_STREAM: true
LLM_SHOW_REASONING: false
```

- `LLM_ENABLE_STREAM`：控制是否边生成边处理回复。
- `LLM_SHOW_REASONING`：控制是否把模型返回的 `reasoning_content` 发送到聊天中。
- 群聊环境通常建议保持 `LLM_SHOW_REASONING: false`。

### ✂️ 分段发送

```yaml
NG_ENABLE_MSG_SPLIT: true
REPLY_SEGMENT_INTERVAL: 1.0
REPLY_MAX_SEGMENTS: 5
```

当前分段规则：

- 不再使用旧版 `*;` 特殊符号分段。
- 检测到双换行 `\n\n` 时自动切成一段发送。
- 每段之间至少等待 `REPLY_SEGMENT_INTERVAL` 秒。
- 最多发送 `REPLY_MAX_SEGMENTS` 段。
- 流式过程中如果超过分段上限，会继续接收完剩余内容，然后作为最后一段发送。

回复后处理：

- 模型输出里整行的分隔符（`---`、`***`、`___`、`===` 等）会先替换为双换行，再按双换行切段，避免分隔线原样进群。
- 同一段内多余双换行会压缩为单换行。
- 会过滤常见 Markdown 语法，包括代码块、标题、列表标记、粗体、链接等。
- 系统提示词要求模型像真实群聊一样说话，不写文章，不频繁分段，不使用 Markdown。

### 🖼️ 多模态图片输入

```yaml
MULTIMODAL_ENABLE: true
MULTIMODAL_MAX_IMAGES: 8
MULTIMODAL_IMAGE_FRESH_MINUTES: 60
```

- 插件会读取 OneBot v11 `image` 消息段中的图片 URL。
- 图片会作为 OpenAI-compatible 的 `image_url` 内容传给模型，并就地保留在发出它的那条消息里（含群聊上下文块），每轮原样重发以命中前缀缓存。
- 动画 GIF 不再原样交给只读首帧的图片接口。`auto` 对 M4、DeepSeek 等视觉模型统一提供带帧号与原时间标签的 JPEG 时序拼图，避免模型支持视频但中转网关不支持 `video_url` 的兼容问题。
- 始终只生成一张拼图，以 80ms 为基础采样间隔：短 GIF 自然少取帧，长 GIF 增大间隔，最多 25 帧。网格按画幅、单格清晰度与像素预算自适应（如 4×6、6×4、5×5），避免固定 2×2 漏计动作或丢失角色细节。
- 仅显式 `gif_mode: video` 时转为 H.264/MP4（固定 `fps=2`、`detail=low`、CRF28），需要可选依赖 `imageio-ffmpeg`。编码失败或 provider 400 拒绝视频时，自动回退到同一原图的时序拼图；处理失败才退化为首帧 JPEG。
- 动图派生内容按原文件哈希与处理器版本缓存，保持跨轮字节稳定；`[图片N]` 与工具取原图的编号表不变。
- `MULTIMODAL_IMAGE_FRESH_MINUTES` 是统一有效期；过期按 30 分钟量化，整点和半点批量退场并重新编号，过期图片在文本中显示为 `[图片已过期]`。
- `MULTIMODAL_MAX_IMAGES` 是上下文中可见图片总数上限（默认 4），超限时只保留当前触发消息中的图片。
- 别人的消息带出的图片另有条数上限：只取最近 2 条消息里的图（更早的不带；最近两条都没带图就不带），触发消息自身图片不受此限。
- 模型看到的 `[图片N]` 是本次请求的显示编号，vision / anime_trace / anima_reverse_tag 工具按同一编号取图。

注意：

- 模型本身必须支持视觉输入。
- 图片 URL 必须能被模型服务访问；插件会自动把 QQ 等私有 URL 下载缓存为 `data:image/...` base64 格式。
- 上游拉图失败或超时（如 400 `Download multimodal file timed out`）会先**静默剥掉本次请求的图片重试**，不把错误抛给群；这类纯网络问题不会清理对话历史，也不会消耗你的重试提示。
- 若确认是**某一张图**拉不动（本次请求只有它一张、剥掉后请求成功），会登记 30 分钟黑名单，期间请求层直接跳过这张图，不再每轮白吃一次 400；多图场景不登记（无法定位，避免误伤）。

### 📨 合并转发消息

- 触发消息本身是合并转发时，会展开成「昵称: 内容」多行文本参与对话；最多读取 **20 条消息 / 4 张图片**。
- 回复一条合并转发时同样展开被转发内容，拼在 `[回复 xxx 的消息]` 前缀里；转发内的图片进入多模态链路，`[图片N]` 编号与被回复消息自身图片连续。
- 单条消息文本截 150 字、整条转发正文总长上限 1200 字，超出标注「内容过长已截断」；嵌套转发只留 `[嵌套合并转发]` 占位，不递归展开。
- 内容经 `get_forward_msg` 获取（协议端已内联 `content` 时直接使用，CQ 码串交给适配器解析）；reply 只给 `message_id` 时兜底调 `get_msg` 取原消息。接口不可用则静默降级为空，不影响本条消息处理。

### 🐰 报错兜底

请求模型失败、上下文超限、400 等错误不再往群里发 `[系统] ...` 文案，改为从 `data/naturel_gpt/gif/` 随机挑一张 gif 发出（目录可随时增删图片；先按本地路径发送，协议端不支持时自动转 base64）。目录为空或两次发送都失败则静默跳过——技术细节只留在控制台与 `data/naturel_gpt/logs/*.error.json`。

上游内容审查（`data_inspection_failed`）同样走这条兜底，但会先按阶梯自救：关流式重试当前请求一次 → 换 `model_mini` 输出 → **剥离图片重试**（不管拦的是图片还是文本），都不行才发 gif。已执行工具的轮次也纳入这套恢复，保留完整工具链，只重发当前模型请求，不会重新执行工具。

### 🛠️ 工具调用

```yaml
LLM_ENABLE_TOOLS: true
LLM_MAX_TOOL_ROUNDS: 3
LLM_TOOL_LOOP_MAX_SECONDS: 180  # 工具调用循环总耗时上限（秒），超时进入终端收尾轮
LLM_DISABLED_TOOLS: []  # 按模块名禁用指定工具，如 pixiv_search
```

插件使用原生工具调用，不再支持旧版 `/#tool&args#/` 文本协议，也不再加载旧扩展系统。

内置工具（`llm_tool_plugins/` 目录，每个工具一个文件）：

| 工具 | 用途 |
|------|------|
| `tavily_search` | Tavily 联网搜索（唯一暴露的搜索工具；Tavily 失败时内部回落博查） |
| `browse_url` | 网页抓取（短链还原 → SSR → Playwright 渲染 → trafilatura → Tavily 服务端代抓兜底） |
| `pixiv_search` | Lolicon API 搜索 Pixiv 图片 |
| `danbooru_search` | Danbooru 标签检索（画图提示词辅助） |
| `bangumi` | Bangumi 番组数据库（单工具 action 分发：search_subject / get_subject / search_character / search_person / calendar） |
| `anime_trace` | AnimeTrace 以图识角色 |
| `anima_reverse_tag` | 参考图提示词反推（随画图工具注册，参考图作画前置步骤） |
| `generate_anima_image` | ComfyUI Anima AI 画图（`anima_generate.py`） |
| `generate_external_image` | 统一画图入口（`external_draw.py`）：按用户点名的模型分流到 seed / nb3c / moss |
| `memory` | 长期记忆（群 / 用户 scope，模型自主维护） |
| `nas_game_list` | NAS 游戏目录查询（白名单群限定） |
| `vision` | 视觉理解：纯文本模型借助独立视觉模型看图 |

新增工具时，建议新增独立 Python 文件，并在 `llm_tools.py` 的注册表中挂载。

#### tavily_search

用途：调用 Tavily API 联网搜索，主搜索工具。

```yaml
TAVILY_API_KEY: []  # 支持多 key，启动时自动选用剩余额度最多的 key
```

配置 key 后自动注册；Tavily 调用失败时自动经内部 fallback 调用博查搜索（不注册独立工具）；仅配置 `BOCHA_API_KEY` 时也会注册本工具并直通博查。

#### bocha_search（内部 fallback）

用途：博查搜索 API，作为 Tavily 的服务端内部 fallback，不注册独立工具 schema。

```yaml
BOCHA_API_KEY: ''
BOCHA_API_BASE: https://api.bochaai.com/v1/web-search
BOCHA_SEARCH_COUNT: 20
```

单次搜索结果数强制为 10-20 条。

#### browse_url

用途：多策略网页抓取：短链还原 → 已知社交平台 SSR → Playwright 渲染 → trafilatura 正文提取 → Tavily Extract 服务端代抓（最终兜底，反爬 / JS 渲染失败场景，需配置 Tavily key）。

```yaml
WEB_FETCH_TIMEOUT: 20
WEB_FETCH_MAX_CHARS: 6000
PLAYWRIGHT_TIMEOUT: 20
```

使用 Playwright 策略前需安装 Chromium（`playwright install chromium`）；trafilatura 为软依赖，未安装自动跳过。

#### pixiv_search

用途：通过 Lolicon API 搜索 Pixiv 图片。

```yaml
LLM_TOOL_LOLICON_CONFIG:
  proxy: null
  r18: 0
  pic_proxy: null
  exclude_ai: true
```

#### danbooru_search

用途：把角色名 / 视觉概念落实成准确的 Danbooru 标签，供画图任务使用。优先国内直连魔搭创空间，失败回落 HuggingFace Space（走 `TOOL_PROXY`）。

```yaml
TOOL_PROXY: ''
```

#### bangumi_search

用途：调用 Bangumi API 搜索动画、书籍、游戏等条目，以及角色和人物信息。

```yaml
BANGUMI_ACCESS_TOKEN: ''
```

如果 `BANGUMI_ACCESS_TOKEN` 为空，工具不会加载。

#### anime_trace

用途：调用 AnimeTrace 开放 API 以图识角色，`image_index` 引用当前对话中的图片。依赖 `MULTIMODAL_ENABLE: true`，无需额外配置。提交前会用 `image_cache.shrink_data_uri()` 把图压到接口的单字段上限（1024KB）以内（AnimeTrace 走 multipart，超限会报 `Part exceeded maximum size of 1024KB.`）。

#### anima_reverse_tag（anima_reverse_tag.py）

用途：调用上游 AnimaTool 服务的 `POST /anima/reverse_tag`（WD14 tagger，与 `COMFYUI_BASE_URL` 同服务）对图片做提示词反推，`image_index` 引用当前对话中的图片，可选 `threshold` 调标签置信度阈值。返回图片分级、角色候选和一份可直接作为 `generate_anima_image` 参数基础的反推标签。用户发图要求参考/照着画时，模型会先调本工具反推，再综合反推结果、图片本身和用户需求调用画图工具。

本工具不参与自动发现，随画图功能一起注册/移除（`enable_anima_tool()` / `disable_anima_tool()`），`rg draw off` 的会话不暴露，无需额外配置。

#### generate_anima_image（anima_generate.py）

用途：调用 ComfyUI Anima 服务生成图片。可选工作流在启动时从服务端动态发现；`rg draw` 按群控制开关与模型，`rg manga` 控制漫画模式。

普通模式也可以主动配图，沿用后台出图和任务编号。漫画模式可用 Anima 表现机器人的动作、神态或当前话题里的具体群友互动。图前有话会先发完，等图片实际发送后再续接，只补充新内容。图片足以表达时，可以只发图。漫画模式触发补图时，mini 模型按明确的作画请求出图，其余情况按当前对话画机器人的场景。MOSS 继续异步出图。

```yaml
COMFYUI_BASE_URL: http://127.0.0.1:8188
COMFYUI_ENABLED: false
ANIMA_CHARACTERS_ENABLE: true   # 人设库带出（见下）
MANGA_IDLE_MINUTES: 5
MANGA_IDLE_ROUNDS: 5
```

#### generate_external_image（external_draw.py + draw_protocols.py）

用途：**统一画图入口**，按用户点名的模型分流到三条工作流。旧的 `generate_moss_image` 已下线，MOSS 并入这里（`model=moss`）。

| 模型 | 协议 | 端点 | 参考图字段 |
|---|---|---|---|
| `seed`（豆包 Seedream） | `images` | `/v1/images/generations` | `image` 数组 |
| `nb3c`（Nano Banana） | `chat` | `/v1/chat/completions` | `image_url` 数组 |
| `moss` | 本机 | `/moss/generate` | 摘要模型润色后提交 |

```yaml
EXTERNAL_DRAW_ENABLE: true
EXTERNAL_DRAW_ENDPOINTS:
  seed:
    protocol: images          # images = /v1/images/generations；chat = /v1/chat/completions
    base_url: https://api.chatanywhere.tech
    api_key: sk-xxx
    model: doubao-seedream-5-5-261028
    size: auto                # auto = 按画幅贴着 ≤2.61M 计费档上限算；也可写死像素值如 1211x2153
    aliases: [seedream, 豆包, doubao]
  nb3c:
    protocol: chat
    base_url: https://api.chatanywhere.tech
    api_key: sk-xxx
    model: gemini-nano-banana-3-c
    aliases: [香蕉, banana]
EXTERNAL_DRAW_WHITELIST:      # 群号 → 该群可用的模型别名（moss 也走这个白名单）
  '123456789': [seed, nb3c]
```

- **触发**：用户点名某个模型 + 有画图意图时才用本工具；没点名模型的作画请求走 `generate_anima_image`。`rg draw force` 下点名模型会注入「必须用该模型」的强制提示。
- **指令**：`rg xdraw <模型> <画面描述>`，可 @机器人 附参考图。
- **白名单**：群号不在 `EXTERNAL_DRAW_WHITELIST` 里就不暴露该工具；私聊一律不可用。
- **任务单号按模型加前缀**：`moss-XXXXXX` / `seed-XXXXXX` / `nano-XXXXXX`，群里一眼能看出是谁画的。
- **图片引用统一格式**：文本里 `[图片N]`（全局可见编号）和 `图N` / `@图N` / `Picture N` / `image N`（位置引用）都认，按出现顺序解析成数组并改写成位置引用 `图 K`。位置引用按**可见图片表排序**取，不指向正在成型的数组（会自指撞图）。消息链路仍用 `[图片N]`，不要改。
- **Seedream 必须走 `image` 数组**：走 `/v1/images/edits` + multipart 文件字段时中转站不映射 image 参数，返回 200 但 `usage.input_images == 0`（参考图静默丢失、构图被整体重绘）。
- **Seedream 尺寸贴 2.61M 上限**：按输出像素分档计费（≤2.61M=0.1144 CA，2.61M–4.63M=0.2024 CA），`size: auto` 按画幅反算到刚好卡在最便宜档（1:1→1614²、16:9→2144×1206、9:16→1206×2144）。
- **Nano Banana 的分辨率参数全部失效**：`size` / `image_config` / `generation_config` 都被中转站静默忽略，只能靠提示词描述。
- **输入图压到 2.6M 像素 / JPEG q85**：更大的 base64 会让中转站 524（**超时照样计费**）。

#### MOSS 后端（moss_generate.py）

用途：作为 `generate_external_image` 的 `moss` 分支，调用上游 MOSS-Image（独立接口 `/moss/*`）出图。MOSS 擅长**画面内中英文字面文字**、漫画分格与海报排版，提示词是新版**混合写法**：结构化 tag 字段（`quality_meta_year_safe` / `count` / `character` / `series` / `appearance` / `artist` / `style` / `tags` / `environment`）+ `nltags` 自然语言句子，需要精确摆放时再加 `elements`。

**职责边界**：主模型只给「画图原始文本」和参考图编号，**不写提示词、不写框位**；提示词由摘要模型（`model_mini`）在 `/moss/knowledge` 下独立写成上述 JSON 后由后台调 `/moss/generate`。MOSS 的 Layout/tag 知识因此不会进入主模型上下文。**采样默认值从 `/moss/schema` 的 `steps.default` 读取**（上游已改 4 步 `res_multistep`，bot 不再写死 8）。

```yaml
MOSS_ENABLE: true   # 上游 /moss/* 不可用时该分支回绝，不影响 seed / nb3c
```

- **两条图片输入路径**：
  - `reference_images` 最多 4 张。默认 `reference_mode="chinoll"`，按出现顺序用第一张作编辑源图，后续图提供细节。选择 `vision` 时按视觉特征重新构图。上游未声明该字段时沿用旧视觉参考。
  - `edit_image` 是独立的 VAE 底图重绘路径，按原图尺寸向上对齐到 16。
- **局部编辑**用 `rg xdraw moss 黄色大衣变成深青色，人物和背景保持原样` 并附图即可。未写编号时按附件顺序使用图片，明确写图号时按引用顺序取图。聊天工具按群白名单提供模式选择。
- **`edit_denoise` 固定 0.70，不暴露给任何模型**（`_EDIT_DENOISE_FIXED`）：不按场景分支、不进主模型 schema、也不让摘要模型输出。0.70 是两类场景都能接受的通用值——漫画（换角色+三格改递进）分格/镜头/气泡全保、台词全对、格序正确、无伪字；评论区截图版式与金额保得住，后两行与小字会漂（模型能力上限）。实测更低无收益：0.60/0.50 在漫画里推不动「吃胡萝卜」这个改动。`denoise=1.0` 会丢弃 VAE latent（模型看不到原图，等于重画），不能用于改图；`_normalize_edit_denoise()` 另有死区护栏，0.33-0.58 一律抬到 0.62。
- **采样**。参考图和普通生成默认 4 步、CFG 1。单独的 VAE 底图重绘仍至少 6 步，减少文字密集画面中的伪字。
- **提示词**。主模型交付画面构思和图片编号，摘要模型独立撰写目标成图。chinoll 强调变动区域和保留细节，vision 可改变姿势、视角和场景。
- **带文字的图只承诺写得下的字**：大致 ≥20px 的关键文字（用户名/标题/正文/按钮/金额/台词）逐字写进 `elements.text`；更小的字（时间戳/点赞数/菜单项/卡片小注）**不给元素、不承诺逐字**，一句话带过即可——这档字号在 1MP 画布上必然渲染成伪字。**验收标准是字形通顺 + 语义合理，不是逐字还原**。
- **分辨率不放大（已证伪）**：用手写固定提示词做对照后确认，原生 912×848 就能把用户名/正文/点赞数全渲染对；之前「必须放大 1.5×」是摘要模型每次重写提示词造成的假象。`_edit_canvas_size()` 只做 16 对齐。
- **真正的变量是摘要模型输出的稳定性**：同一底图 + 同一构思，两次调用给出的 elements 数、bbox 精度都不一样，渲染结果能差很多。对策：① 摘要模型与主对话**共享 `reasoning_effort`**；② 提示词给硬性框位规范（一文本块一框、框高≈字号 1.5 倍、徽章并进相邻框）；③ 改图首版没给 elements 就带提醒重试一次。
- **漫画排版从右往左**：分格与气泡顺序都是右→左、上→下，任务书要求点明「右下/中间/左下」位置；上游 `moss_expert.md` 同步。
- **参考图落盘**：`%TEMP%/atrI_moss_refs/<task_id>/<序号>_<md5>.<ext>`，每任务独立目录（不同群并发不会共用路径），24 小时自动清理；可见图片表在工具入口同步快照，日志记来源 URL（去 query）与 md5。
- **内容尺度**：本群解锁内容限制（`rg nolimit on`）时，摘要模型会额外收到一条 `MOSS_UNLOCK_RULES`（与 anima 漫画兜底同口径），要求如实描述、不自行弱化。
- **回传**：返回 `moss-XXXXXX` 任务编号（不提预计耗时），画完自动发图并在消息里带同一编号；工具结果与调用记录在历史里被抹除（`[作画记录]` + 编号占位符），与 anima 一致。
- 摘要模型不可用或输出不合法时退化为纯 tag/nltags 出图；Layout 被上游拒绝时再退一次。

#### 人设库带出（anima_characters.py，不是工具）

人物人设统一存放在上游 AnimaTool 的人设库（`GET /anima/characters`，与 `COMFYUI_BASE_URL` 同一服务），群友在人设库网页上增改，**bot 只匹配和读取、不写入**，记忆也不再保存人设。人设只存画图用的外观信息，自然语言只有「外观描述」一个字段（绘制注意也写在里面）。

- **只服务于画图**：只在本条消息画图功能实际启用时带出——漫画模式、`rg draw force/on` 恒启用，`auto` 需要触发消息含画图关键词，`off` 不启用；画图服务离线时也不带出。

- 触发消息提到某个人设的名称或别名时（**发言者自己的名字也算**；历史触发句的人设当时已带出，背景上下文块不扫），把人设带出到该轮触发消息前的 system 块；bot 自己的人设（当前人格名 / bot 昵称）不带出，已在人格 md 里定义；该轮有用户印象块就并进去共用一条（`[用户印象: 昵称]…` + `[人设资料]…`），否则单独一条 `[人设资料]`。
- 窗口内已经带出过的人设不重复带出；块随所在轮一起裁剪/摘要删除，之后再被提到时重新带出；上游改过人设（`updated_at` 变化）会再带出一次并标注「人设已更新」。
- 带出的内容：count / 角色 / 作品 / 画师、基础外观标签、造型、外观描述；未解锁内容限制的群不带出 NSFW 人设。
- 人设列表带 ETag 缓存，每 60 秒后台校验一次；上游离线时沿用上次缓存，不影响对话。

#### memory

用途：长期事实记忆。群记忆（`group` scope）按群保存、本群所有人格共享；个人记忆（`user` scope）按用户保存、跨群共享。支持保存 / 删除 / 批量整理，无需额外配置。旧版的 `rg mem global` 开关已移除（统一为原开关打开时的行为，旧数据加载时自动合并）。

#### nas_game_list

用途：查询 NAS 上的游戏合集目录并生成下载链接，仅在白名单群暴露。

```yaml
NAS_GAME_ROOT_PATH: ''
NAS_GAME_UPLOAD_PATH: ''
NAS_GAME_BASE_URL: ''
NAS_GAME_WHITELIST_GROUPS: []
NAS_GAME_SYNC_RECORDS_PATH: ''  # 同步服务记录文件，为空则不读取
```

#### vision

用途：主模型为纯文本模型（profile `multimodal: false`）时，注入 `vision` 工具，让主模型调用独立视觉模型理解对话中的图片。

```yaml
# 在 OPENAI_PROFILES 的对应 profile 中配置：
model_vision: deepseek-flash  # 视觉模型名（默认值即为多模态的 deepseek-flash）
model_vision_base_url: ''     # 可选，默认复用 profile 的 base_url
model_vision_api_keys: []     # 可选，默认复用 profile 的 api_keys
model_vision_max_tokens: 0    # 可选
```

### 🎭 人格加载

人格不再从配置文件 `PRESETS` 手写加载。`PRESETS` 在配置文件中会保持为空，仅作为运行时动态人格承载字段。

当前支持两类人格来源：

- 单个 Markdown 人格文件。
- 固定格式 skill 人格文件夹。

人格加载目录固定为 `naturel_gpt_config.yml` 所在目录下的 `personas` 子文件夹。默认配置下就是：

```text
config/personas/
```

同一个目录中可以混放 `.md` 单文件人格和 skill 形式的人格文件夹，不需要额外配置路径。

默认人格通过配置文件中的 `DEFAULT_PERSONA` 指定：

```yaml
DEFAULT_PERSONA: SOUL
```

如果 `DEFAULT_PERSONA` 为空或名称不存在，会使用扫描到的第一个人格；如果没有扫描到任何人格，会使用内置 `default` 人格。

#### 单个 Markdown 人格

规则：

- `.md` 文件会直接全文作为人格提示词。
- 人格名称取文件名，不含扩展名。

示例：

```text
config/personas/SOUL.md
```

加载后人格名为：

```text
SOUL
```

#### Skill 文件夹人格

规则：

- 整个文件夹作为一个人格输入。
- 人格名称取文件夹名中第一个 `-` 之前的部分。

示例：

```text
小春-skill-main
```

加载后人格名为：

```text
小春
```

固定读取顺序：

```text
SKILL.md
soul.md
limit.md
resource/behavior_guide.md
resource/key_life_events.md
resource/relationship_dynamics.md
resource/speech_patterns.md
```

`SKILL.md` 会过滤顶部 YAML front matter 和通用激活模板，例如 `Roleplay Rules`、语言规则、退出角色扮演、默认激活、激活方式等。其它文件按固定顺序完整注入系统提示词。

### 🎮 rg 指令

人格会在以下场景动态刷新：

- 插件加载配置时。
- 执行 `rg`。
- 执行 `rg list`。
- 执行 `rg set <人格名>`。
- 执行 `rg query <人格名>`。

常用指令：

```text
rg                      # 人格列表与状态
rg list                 # 列出可用人格
rg set <人格名>          # 切换人格
rg query <人格名>        # 查看人格详情
rg reload_config        # 重载配置
rg reset                # 清空当前会话上下文（保留记忆/印象/昵称）
rg model [profile]      # 查看/切换本群 OpenAI profile
rg nn [昵称]            # 自定义昵称（查询/设置/清除）
rg mem                  # 查看记忆；rg mem clear <group|user|all> 清除
rg draw [force|on|auto|off]  # AI 画图开关
rg draw <模型名>         # 切换画图工作流
rg draw-XXXXXX          # 查询画图任务提示词
rg manga [on|off|画风]   # 漫画模式
rg xdraw moss <画面描述>   # 附图时默认编辑首图，模型须在本群白名单内

rg nolimit [on|off]     # 内容限制解锁（每群独立）
rg stat                 # 当日运行统计；rg stat reset 清空（管理员）
rg help                 # 帮助
```

`rg` 和 `rg list` 会展示当前可用人格列表。新增或修改人格文件后，通常不需要重启 Bot，直接执行 `rg` 或 `rg set <人格名>` 即可触发动态加载。

### 🧠 上下文管理设计

本插件的上下文管理核心目标是：**在维持长对话连贯性的同时，让 prompt 前缀尽量稳定、避免重复注入和旧信息残留，从而提升缓存命中率并降低 token 浪费**。

#### 四层系统消息结构

最终发送给模型的对话上下文由 4 条头部系统消息 + 结构化历史消息 + 尾部记忆提醒（可选）组成：

1. **System 1 — 角色与响应规则**  
   人格设定、基础响应规则、工具基础规则、画图行为短规则。这条消息最稳定，用于最大化 prompt 缓存命中。

2. **System 2 — 模型专用追加提示词**  
   仅当前 profile 配置了 `extra_prompt` 时注入；画图知识常驻 `generate_anima_image` 的 schema description，不再占用系统消息。

3. **System 3 — 压缩上下文摘要**  
   会话级变化的摘要，侧重话题连贯性与群历史，格式固定为：
   - `[当前话题]`：当前讨论焦点、进展和未决问题，体现话题如何演变。
   - `[群历史]`：按日期（到天）记录的高信号群事件、共同约定和关键决策。

4. **System 4 — 当前状态**  
   `[当前状态]`：群记忆 + 当前日期。低频变化内容放头部：平时整段历史都能命中前缀缓存，仅记忆变更或跨天时失效一次。

尾部 **记忆提醒**（`[记忆提醒]`，仅群记忆接近上限时出现）单独注入在触发消息之前（本轮 flush 的 context_only 之后）：其出现与否取决于记忆条数阈值，放头部会让阈值两侧各打穿一次前缀缓存，故放尾部；且行动指令离触发消息更近，模型更容易照做。

#### 记忆链路三层分工

- **上下文摘要**（System 3）：会话/群层面。侧重当前话题的连贯性与群历史（事件、约定、决策）。
- **用户印象**（per-turn system）：用户个人层面。侧重性格、爱好、习惯、偏好倾向与互动模式，随触发轮注入。
- **remember 记忆工具**（头部 System 4 `[群记忆]` / 印象内 `[你的记忆]`）：长期事实层面。只记重要且长期有效的客观事实（称呼、生日、规则约定）和用户主动要求记住的内容。
- **人设库**（印象块内 `[人设资料]`）：人物外观与造型，由上游人设库统一管理，画图时触发句提到才带出，不进记忆。

三层的生成/使用提示词各自声明了职责边界，并且摘要与印象生成时会把已保存的记忆内容一并交给模型参考，尽量避免同一信息在多层重复记录。

#### 历史消息结构

一条真实的历史对话轮按顺序组织为：

```text
[system 触发者印象 / 人设资料（仅首次出现或新被提到时）]
[user 触发句]
[assistant 回复]
[system 工具摘要（可选）]
```

- **用户印象只注入触发者**：固定只注入触发该轮对话的用户的印象，不额外注入被提到的其他用户。
- **人设资料按提及带出**：画图功能启用时，触发句提到的人设（含发言者本人，bot 自己除外）并进同一条前导 system，窗口内只带出一次，随轮次裁剪。
- **同一用户印象只注入一次**：同一 `user_id` 的印象在整个当前上下文中只注入一次，绑定到该用户首次触发的轮次，避免重复和缓存抖动。
- **印象与轮次同步**：印象 system 消息跟随其所属 user 轮次一起进入上下文，并在该轮次被裁剪时一起移除；触发者下一次触发时，会按 `chat_impressions` 中的最新印象重新注入，避免旧印象残留。
- **非触发消息缓冲**：不需要回复的群消息不写入 `prompt_messages`，而是先进入 `_recent_context_buffers` 临时缓冲区；当下一条触发消息到达时，以 `context_only` system 消息 flush 到触发句之前。`context_only` 为 append-only：每轮 flush 追加一条、不清旧，随所在区间被裁剪/摘要一并淘汰。

#### 上下文压缩与摘要

```yaml
CONTEXT_TOKEN_BUDGET: 32768
CONTEXT_WINDOW_SIZE: 10
CONTEXT_COMPRESS_THRESHOLD_RATIO: 1.0
CONTEXT_SUMMARY:
  enabled: true
  target_chars: 800
  pressure:
    max_rounds: 30
    round_headroom: 2
    token_budget_ratio: 0.875
  idle:
    minutes: 30
    keep_rounds: 5
    min_saved_tokens: 2048
```

- **连续对话**：示例中，请求最多取 30 轮。达到第 28 轮，或本地估算达到 token 预算的 87.5%，可以启动异步摘要，保留最近至少 `CONTEXT_WINDOW_SIZE` 轮原始对话。
- **空闲对话**：从回复与循环邮箱收尾时开始计时。静默满 30 分钟，预计净省至少 2,048 token 时才启动，保留最近至少 5 轮原始对话。成功后直接应用新摘要。有新触发时取消等待。
- **兼容旧配置**：旧版 `CONTEXT_SUMMARY_ENABLED` 和 `CONTEXT_SUMMARY_TARGET_CHARS` 分别迁移到 `enabled` 和 `target_chars`，新节中明确填写的值优先。`pressure.max_rounds` 省略或设为 `null` 时，沿用基础窗口加 3–10 轮的推导方式。`idle.keep_rounds` 省略或设为 `null` 时，取 `CONTEXT_WINDOW_SIZE` 的一半并向上取整。
- 基础窗口 = `CONTEXT_WINDOW_SIZE + int(CONTEXT_WINDOW_SIZE × CONTEXT_COMPRESS_THRESHOLD_RATIO)`，用于非触发消息缓冲、关闭摘要时的轮数上限，以及推导省略的 `pressure.max_rounds`。
- 摘要只针对**溢出的完整轮次**生成；生成成功后删除这些完整轮次（`context_only` 消息不豁免，随溢出区间一并删除）。
- 摘要 prompt 按职责分层，与其它记忆层互不重复：
  - 摘要只记会话/群层面内容：当前话题进展与演变、群事件、约定和决策。
  - 性格、兴趣、说话风格等个人特质属于 `[用户印象]` 的职责，不重复记录。
  - 称呼、生日等长期事实属于 remember 记忆工具的职责；已保存的群记忆会一并交给摘要模型，避免重复。
  - 新信息覆盖旧摘要中重复或过时的部分，避免同一件事反复累积。
- 摘要字数软目标由 `CONTEXT_SUMMARY.target_chars`（默认 800）控制，profile 的 `max_summary_tokens` 可覆盖。硬截断为软目标的 2 倍。

#### 用户印象更新

- 用户印象随上下文压缩任务一并更新。
- 印象侧重用户个人层面：性格与说话风格、爱好与习惯、偏好倾向、与 Bot 的关系和互动模式；不记群话题事件（摘要职责），也不重复已保存的用户记忆（生成时会附上该用户已保存的记忆供参考）。
- 印象字数软目标由 `IMPRESSION_TARGET_CHARS`（默认 200）控制，硬截断为软目标的 2 倍。
- 只使用**本次溢出轮次中**该用户的对话内容 + 旧印象进行总结，不更新所有有历史的用户。
- 摘要裁剪删除溢出轮次（含其前导印象 system）后，下次该用户触发时上下文中已无其旧印象，自然注入更新后的新印象，避免重复和残留。

#### 裁剪与孤立清理

- 所有上下文裁剪都按**完整轮次**进行：从最旧的非触发 user 开始，连同其 assistant、tool 消息、工具摘要 system 一起删除；遇到下一轮 user 的前导印象则停止收集，确保印象 system 跟随其所属轮次。
- `context_only` 消息不参与轮数统计；append-only 追加，裁剪/摘要时不豁免、随所在区间一并删除（当轮新 flush 的 context_only 位于最新触发轮之前，随该轮存续）。
- 清理孤立 assistant/tool 消息，避免历史中出现没有真实 user 承接的 assistant 或没有对应 assistant 调用的 tool 结果。

---

## 🗃️ 数据与迁移

### 数据文件

运行时聊天数据默认保存到：

```text
data/naturel_gpt/naturel_gpt.json
```

日志默认保存到：

```text
data/naturel_gpt/logs/
```

- `.latest.json`：每次 LLM 请求的请求与响应快照。
- `.summary.json`：每次摘要任务的请求与响应。
- `.error.json`：请求失败时的 prompt 快照。

不要手动编辑运行时聊天数据，除非已经停止 Bot 并确认数据结构兼容。

### 迁移说明

- 旧版扩展系统已移除，不再使用 `NG_EXT_PATH`、`NG_ENABLE_EXT`、`NG_EXT_LOAD_LIST`。
- 不再依赖 `data/naturel_gpt/extensions/` 作为人格或扩展默认目录。
- 不再支持模型输出 `/#tool&args#/` 调用工具。
- 工具统一迁移到 `llm_tool_plugins/`，并通过原生工具调用执行。
- 人格统一从 `naturel_gpt_config.yml` 同级的 `personas` 子目录加载，可混放 `.md` 文件和 skill 文件夹。
