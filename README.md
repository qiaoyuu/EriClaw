eriClaw — AI Coding Agent with Slack Integration (Python)

eriClaw 是一个完全自研的 AI 编程助手，集成在 Slack 中，通过 DM 或 @提及 与用户交互，帮助完成软件开发任务。基于 Python asyncio 构建，支持 Docker 沙箱隔离、Anthropic API 兼容层、流式响应、并行工具执行、上下文压缩等特性。

---

## 目录

- [架构总览](#架构总览)
- [目录结构](#目录结构)
- [快速开始](#快速开始)
- [核心模块详解](#核心模块详解)
  - [入口与事件处理](#1-入口与事件处理)
  - [Agent 系统](#2-agent-系统)
  - [LLM 抽象层](#3-llm-抽象层)
  - [工具系统](#4-工具系统)
  - [沙箱执行层](#5-沙箱执行层)
  - [Slack 上下文管理](#6-slack-上下文管理)
  - [会话与持久化](#7-会话与持久化)
  - [文件事件系统](#8-文件事件系统)
- [配置与环境变量](#配置与环境变量)
- [部署与运行](#部署与运行)
- [扩展指南](#扩展指南)
- [架构决策记录 (ADR)](#架构决策记录-adr)

---

## 架构总览

```
Slack（Socket Mode）
      ↕ WebSocket
┌─────────────────────────────────────┐
│        __main__.py (入口)            │
│  ┌──────────┐  ┌──────────────────┐ │
│  │events.py │  │ ChannelQueue     │ │
│  │ (文件事件) │  │ (每频道队列)      │ │
│  └──────────┘  └──────┬───────────┘ │
│                       ▼             │
│  ┌─────────────────────────────────┐│
│  │        agent.py                 ││
│  │  AgentManager → AgentRunner     ││
│  └──────────────┬──────────────────┘│
│                 ▼                   │
│  ┌─────────────────────────────────┐│
│  │      agent_core.py              ││
│  │    Agent（主循环 + 工具执行）      ││
│  └──┬──────────────┬───────────────┘│
│     ▼              ▼                │
│  ┌──────┐   ┌──────────┐            │
│  │ LLM  │   │  Tools   │            │
│  │抽象层 │   │ (8 tools)│            │
│  └──┬───┘   └────┬─────┘            │
│     ▼            ▼                  │
│  ┌──────────────────────────────┐   │
│  │       sandbox.py              │  │
│  │   HostExecutor / DockerExecutor│ │
│  └──────────────────────────────┘   │
└─────────────────────────────────────┘
```

### 数据流

1. Slack 消息通过 Socket Mode WebSocket 到达
2. `__main__.py` 按频道入队到 `ChannelQueue`（保证串行处理）
3. `AgentRunner.run()` 处理消息，内部驱动 `Agent` 主循环
4. `Agent._runLoop()` 交替调用 LLM 和并行执行工具
5. LLM 调用经过 LLM 抽象层路由到对应 Provider
6. 工具执行通过 `Executor`（host 或 Docker）执行系统命令
7. 结果通过 `SlackContext` 实时推送到 Slack

---

## 目录结构

```
eriClaw/
├── src/
│   ├── __main__.py           # 入口：Slack 连接、事件分发、启动
│   ├── agent.py              # AgentManager & AgentRunner
│   ├── agent_core.py         # Agent 核心：主循环、工具执行、上下文压缩
│   ├── prompt.py             # System prompt 构建
│   ├── events.py             # 文件事件系统（immediate/one-shot/periodic）
│   ├── slack_context.py      # Slack 消息实时更新管理
│   ├── store.py              # ChannelStore：附件下载、log.jsonl 持久化
│   ├── session.py            # SessionManager、AuthStorage、SettingsManager
│   ├── sandbox.py            # 沙箱执行层（Host / Docker）
│   ├── log.py                # 彩色日志工具
│   ├── llm/
│   │   ├── client.py         # LLM 客户端：API 调用、流式解析
│   │   ├── provider_registry.py  # Provider 注册中心与路由
│   │   ├── types.py          # 类型定义
│   │   └── providers/
│   │       └── anthropic.py  # Anthropic Messages API Provider
│   └── tools/
│       ├── __init__.py       # 工具集组装
│       ├── bash.py           # 命令执行工具
│       ├── read.py           # 文件读取工具
│       ├── write.py          # 文件写入工具
│       ├── edit.py           # 精确替换编辑工具
│       ├── grep.py           # 文件内容搜索工具
│       ├── glob_.py          # 文件名模式搜索工具
│       ├── ls.py             # 目录列表工具
│       └── attach.py         # 文件上传工具（Slack）
├── data/                     # 工作数据目录
│   ├── {channelId}/
│   │   ├── context.jsonl     # Agent 会话上下文
│   │   ├── log.jsonl         # 消息日志
│   │   ├── MEMORY.md         # 频道级记忆
│   │   ├── scratch/          # scratch 文件
│   │   └── attachments/      # 下载的附件
│   ├── attachments/          # 全局附件存储
│   └── events/               # 文件事件（JSON 文件）
├── workspace/                # Workspace 记忆目录
├── logs/                     # 日志
├── .env                      # 环境变量（不在 git 中）
├── pyproject.toml            # 项目配置
└── README.md
```

---

## 快速开始

### 前置要求

- Python 3.10+
- Slack App（启用 Socket Mode）+ App-Level Token + Bot Token

### 安装与启动

```bash
# 安装依赖
pip install -r requirements.txt

# 或用 uv（推荐）
uv sync

# 配置环境变量
cp .env.example .env
# 编辑 .env 填入 Slack/LLM 配置

# 开发启动
python -m eri

# 后台运行（Linux/Mac）
nohup python -m eri > eri.log 2>&1 &

# 后台运行（Windows）
start /B python -m eri > eri.log
```

### Docker 沙箱模式

```bash
# 使用 Docker 容器作为沙箱
python -m eri --sandbox docker:eriClaw-sandbox
```

---

## 核心模块详解

### 1. 入口与事件处理

**`src/__main__.py`** — 应用入口，负责：

- 加载 `.env` 环境变量
- 初始化 Slack Socket Mode 客户端（`slack_sdk.socket_mode`）
- 建立 `ChannelQueue`（每频道串行消息队列）
- 初始化 `AgentManager`
- 注册 Slack 事件处理（`app_mention`、`message`）告诉 Slack Bot 遇到某类事件时执行哪段代码。
- 启动时回溯频道历史消息到 `log.jsonl`
- 启动文件事件监控

**ChannelQueue 设计：**

```
ChannelQueue 保证每个频道的消息串行处理。
同一频道的消息排队等待，不同频道可以并行。
队列满（>5）时丢弃新事件。
```

**消息处理流程（`processEvent`）：**

1. 过滤：跳过 bot 自身消息、非 DM/非 @提及
2. `stop` 命令处理：中止当前正在运行的任务
3. 附件下载（如有）
4. 构造 `SlackContext`
5. 格式化消息（添加时间戳、用户名、附件信息）
6. 调用 `AgentRunner.run()` 处理
7. 处理 `[SILENT]` 响应（静默模式）
8. 将最终回复推送到 Slack

### 2. Agent 系统

#### AgentManager (`src/agent.py`)

**全局管理器，维护所有频道的 `AgentRunner` 实例：**

```python
agent_manager.get_channel(channel_id)  # 获取或创建频道的 Runner
agent_manager.is_running(channel_id)   # 检查是否正在运行
agent_manager.abort(channel_id)        # 中止任务
```

`createModel()` 根据环境变量构建模型配置：

| 环境变量 | 作用 | 默认值 |
|---------|------|--------|
| `LLM_MODEL_ID` | 模型 ID | `MiniMax-M2.7` |
| `LLM_BASE_URL` | API 地址 | `https://api.anthropic.com` |
| `LLM_PROVIDER` | Provider 名 | `anthropic` |
| `LLM_API` | API 协议 | `anthropic-messages` |
| `LLM_CONTEXT_WINDOW` | 上下文窗口 | `128000` |
| `LLM_MAX_TOKENS` | 最大输出 token | `8192` |
| `LLM_REASONING` | 是否启用 reasoning | `false` |

#### AgentRunner (`src/agent.py`)

**单频道 Agent 会话管理：**

- `ensure_session()` — 初始化 SessionManager、Agent、工具集
- `run(user_message, ctx, exclude_slack_ts)` — 处理用户消息主入口
  - 设置 system prompt（含 workspace 路径、记忆、频道/用户映射）
  - 从 `log.jsonl` 同步离线期间的消息到上下文
  - 订阅 Agent 事件并映射到 Slack 更新
  - 调用 `Agent.prompt()` 执行主循环

**事件 → Slack 映射：**

| Agent 事件 | Slack 行为 |
|-----------|-----------|
| `tool_execution_start` | 主消息追加 `_→ toolName: label_` |
| `tool_execution_end` | 线程回复结果（✓/✗）+ 截断的输出 |
| `compaction_start` | 主消息追加 `_正在压缩上下文..._` |
| `compaction_end` | 线程回复压缩统计（Xk → Yk）+ 自动写入长期记忆到 MEMORY.md |

#### Agent 核心 (`src/agent_core.py`)

**Agent 类** — **状态机实现的主循环**：

```
Agent.prompt(text)
  └─ _run_loop(signal)
       ├─ 1. _compact_if_needed() ← 检查 token 阈值
       ├─ 2. _stream_response()  ← 调用 LLM 流式 API
       ├─ 3. 解析工具调用
       ├─ 4. _execute_tools_parallel() ← asyncio.gather
       └─ 5. 回到 1（最多 50 次迭代）
```

1、**上下文压缩（Compaction + 自动长期记忆）：**

```
触发条件:    估计 token > contextWindow × 75%
压缩策略:    保留最近 3 轮对话，压缩之前内容为摘要
摘要生成:    用 LLM 自身对历史消息做摘要（输出 JSON，含 summary + memory_update）
长期记忆:    memory_update 自动追加到频道 MEMORY.md（持久化跨会话保留）
消息结构:    [compactionSummary{summary, memory_update}, keepMessages...]
```

2、**Token 估算：**

```python
# 粗略估计：每 3 字符 ≈ 1 token
len(text) / 3 + len(json.dumps(arguments)) / 3 + 5  # overhead
```

3、**流式 LLM 调用**：_stream_response() 通过 provider_registry.stream() 消费 SSE事件流，内部消息格式转换在 anthropic provider 中完成。每次 text_delta / toolcall_delta 都发出事件给 UI更新。

4、**解析 tool_use**：从 assistant 回复的 content 中过滤出 type == "toolCall" 的 block。如果有 →下一轮继续；没有（纯文本回复）→ 结束循环。

5、**并行工具执行：**

阶段 1 (串行): 逐个发出 tool_execution_start 事件 → Slack UI 顺序展示
阶段 2 (并行): asyncio.gather(return_exceptions=True) 同时执行所有工具
                 每个工具独立 try/except，错误隔离
阶段 3 (串行): 逐个发出 tool_execution_end 事件

然后把 assistant_msg + 所有 tool_result 追加到 self._messages，下一轮循环 LLM 会看到工具执行结果。

```python
# 使用 asyncio.gather(..., return_exceptions=True) 并行执行所有工具
# 先发出所有 tool_execution_start 事件
# 再并行执行，逐个发出 tool_execution_end
```

6、**工具结果自动截断：**

每次工具执行结果在追加到 `self._messages` 前，对过大的文本内容自动截断（默认 3000 字符 ≈ 1000 tokens）。这是防止写/读大文件时 token 爆炸的第一道防线。

```
截断阈值:   单个工具结果文本 > 3000 字符
触发场景:   read 大文件返回的内容、bash 命令的大量输出
处理方式:   保留前 3000 字符，末尾附加截断提示 + 原文大小
恢复方式:   LLM 需要完整内容时通过 read 工具按需读取，不再保留在上下文中
设计思想:   上下文中的工具结果只做"摘要确认"，不存"完整数据"
```

与上下文压缩（Compaction）的区别：压缩是 **被动的、事后的**（触底才做），截断是 **主动的、事前的**（每次 tool result 入队时执行）。两者配合：截断减少单次写入量，压缩清理历史堆积。

**核心源码** (`src/agent_core.py`)：

```python
class Agent:
    def __init__(self, options):
        self.system_prompt = options["initialState"]["systemPrompt"]
        self.model = options["initialState"]["model"]
        self.tools = list(options["initialState"]["tools"])
        self._messages = []
        self._listeners = set()

    def subscribe(self, listener):
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)

    async def prompt(self, text):
        self._messages.append({
            "role": "user",
            "content": [{"type": "text", "text": text}],
        })
        await self._run_loop(signal)

    async def _run_loop(self, signal):
        has_tool_calls, iterations = True, 0
        while has_tool_calls and iterations < 50:
            iterations += 1
            if signal.get("abort"): raise _AbortError()

            await self._compact_if_needed(signal)
            assistant_msg = await self._stream_response(...)

            tool_calls = [c for c in assistant_msg.get("content", [])
                          if c.get("type") == "toolCall"]
            has_tool_calls = len(tool_calls) > 0

            if has_tool_calls:
                tool_results = await self._execute_tools_parallel(
                    assistant_msg, tool_calls, signal)
                self._messages.append(assistant_msg)
                for tr in tool_results:
                    self._messages.append(tr)
            else:
                self._messages.append(assistant_msg)
                break

    async def _execute_tools_parallel(self, assistant_msg, tool_calls, signal):
        # 串行发出 start 事件 → 并行执行 → 串行发出 end 事件
        for tc in tool_calls:
            await self._emit({"type": "tool_execution_start", ...})
        async def _execute_one(tc):
            tool = next(t for t in self.tools if t["name"] == tc["name"])
            return await tool["execute"](tc["id"], tc["arguments"], signal)
        results = await asyncio.gather(
            *[_execute_one(tc) for tc in tool_calls], return_exceptions=True)
        return [r for r in results
                if r is not None and not isinstance(r, Exception)]

    async def _compact_if_needed(self, signal):
        if estimate_tokens(self._messages) < self.model["contextWindow"] * 0.75:
            return
        # 保留最近 3 轮纯文本回复，LLM 摘要压缩历史，提取 memory_update
        result = await self._generate_summary(compact_messages, signal)
        summary, memory_update = result.get("summary"), result.get("memory_update")
        self._messages = [summary_message, *kept_messages]
```

### 3. LLM 抽象层

#### 架构

```
client.py (入口)
    │ 注册 Provider
    ▼
provider_registry.py (路由中心)
    │  match() 匹配
    ▼
anthropic.py (Provider 实现)
```

**Provider 接口定义：**（模型调用适配器(adapter)）

```python
provider = {
  "name": "anthropic",            # 唯一标识
  "api": "anthropic-messages",    # API 协议名
  "match": lambda model: ...,     # 判断是否匹配
  "stream": async gen...,         # 流式调用，用户看到步骤反馈
  "complete": async function...,  # 非流式调用
}
```

每个 Provider 是一个 dict，通过 `match(model)` 判断是否匹配，通过 `stream()`/`complete()` 实现调用。

**注册中心 (`src/llm/provider_registry.py`)：**

```python
register_provider(provider)    # 注册 Provider
resolve_provider(model)        # 根据 model.api 匹配 Provider
stream(model, context, opt)    # 流式转发
complete(model, context, opt)  # 非流式转发
```

**Anthropic Provider (`src/llm/providers/anthropic.py`)：**协议适配

- 消息格式转换：`to_anthropic_format()` 将内部消息转为 Anthropic Messages API 格式
- 工具格式转换：`to_anthropic_tools()` 将内部工具定义转为 Anthropic 格式
- SSE 解析：`parse_sse()` 流式解析 Server-Sent Events，逐行解析流数据。
- 支持的内容类型：`text`、`tool_use`、`thinking`
- 停止原因映射：`end_turn→stop`, `max_tokens→length`, `tool_use→toolUse`

**流式事件类型：**

| 事件类型 | 触发时机 | 数据 |
|---------|---------|------|
| `start` | 开始响应 | `partial` 初始消息 |
| `text_start` | 文本块开始 | `contentIndex`, `partial` |
| `text_delta` | 文本增量 | `contentIndex`, `delta`, `partial` |
| `thinking_start` | thinking块开始 | `contentIndex`, `partial` |
| `thinking_delta` | thinking增量 | `contentIndex`, `delta`, `partial` |
| `toolcall_start` | 工具调用开始 | `contentIndex`, `partial` |
| `toolcall_delta` | JSON 参数增量 | `contentIndex`, `delta`, `partial` |
| `toolcall_end` | 工具调用结束 | `contentIndex`, `toolCall`, `partial` |
| `done` | 完成 | `reason`, `message` |

### 4. 工具系统

**`src/tools/__init__.py`** 组装 8 个工具供 Agent 使用：

| 工具 | 文件 | 功能 | 关键参数 |
|------|------|------|---------|
| `bash` | `bash.py` | 执行 shell 命令 | `command`, `timeout` |
| `read` | `read.py` | 读取文件内容 | `path`, `offset`, `limit` |
| `write` | `write.py` | 创建/覆盖文件 | `path`, `content` |
| `edit` | `edit.py` | 精确文本替换 | `path`, `oldText`, `newText` |
| `grep` | `grep.py` | 正则搜索文件内容 | `pattern`, `path`, `glob`, `maxResults` |
| `glob` | `glob_.py` | 按文件名模式搜索 | `pattern`, `path`, `maxResults` |
| `ls` | `ls.py` | 列出目录结构 | `path`, `depth`, `showHidden` |
| `attach` | `attach.py` | 上传文件到 Slack | `filePath`, `title` |

**工具接口规范：**

```python
{
  "name": "tool_name",
  "label": "显示名",
  "description": "工具描述",
  "parameters": { /* JSON Schema 格式的参数字典 */ },
  "execute": async lambda tool_call_id, args, signal: {
    "content": [{"type": "text", "text": "..."}],
  },
}
```

**关键实现细节：**

- **Bash**：输出截断至最后 10MB；跨平台进程树终止（Windows `taskkill /T /F`，Unix `killpg`）
- **Read**：自动检测总行数；支持分页读取；截断提示使用 offset 继续
- **Edit**：使用 oldText/newText 精确匹配替换；要求 oldText 唯一匹配
- **Grep**：使用 `rg`（ripgrep）作为后端
- **Glob**：使用 Python glob 模块；排除 `__pycache__`/`.git`/`node_modules`
- **LS**：使用 `ls`/`find` 命令；最大 depth 4
- **Attach**：上传文件到 Slack 频道，支持自定义文件名

**核心源码** (`src/tools/`) — 每个工具是一个 dict，通过 `executor.exec()` 执行系统命令：

```python
# bash.py — 命令执行，截断 512KB / 5000 行
def create_bash_tool(executor):
    async def execute(tool_call_id, args, signal=None):
        result = await executor.exec(args["command"],
                                     {"timeout": args.get("timeout"), "signal": signal})
        output = (result.stdout or "") + ("\n" + result.stderr if result.stderr else "")
        if result.code != 0:
            raise Exception(f"{output}\n\n命令退出码: {result.code}")
        return {"content": [{"type": "text", "text": output}]}
    return {"name": "bash", "description": "Execute bash commands", ..., "execute": execute}

# read.py — 文件读取，wc -l 获总行数，tail 分页
def create_read_tool(executor):
    async def execute(tool_call_id, args, signal=None):
        count = await executor.exec(f"wc -l < {path}", {"signal": signal})
        total = int(count.stdout.strip()) + 1
        cmd = f"cat {path}" if offset is None else f"tail -n +{offset} {path}"
        result = await executor.exec(cmd, {"signal": signal})
        content = "\n".join(result.stdout.split("\n")[:limit]) if limit else result.stdout
        return {"content": [{"type": "text", "text": content or "(空文件)"}]}
    return {"name": "read", ..., "execute": execute}

# write.py — 文件创建/覆盖
def create_write_tool(executor):
    async def execute(tool_call_id, args, signal=None):
        cmd = f"mkdir -p {dir} && printf '%s' {content} > {path}"
        await executor.exec(cmd, {"signal": signal})
        return {"content": [{"type": "text", "text": f"写入 {len(content)} 字节"}]}
    return {"name": "write", ..., "execute": execute}

# edit.py — 精确文本替换（要求 oldText 唯一匹配）
def create_edit_tool(executor):
    async def execute(tool_call_id, args, signal=None):
        content = (await executor.exec(f"cat {path}", {"signal": signal})).stdout
        if content.count(old_text) != 1:
            raise Exception(f"找到 {content.count(old_text)} 处匹配，必须唯一")
        new = content.replace(old_text, new_text, 1)
        await executor.exec(f"printf '%s' {new} > {path}", {"signal": signal})
        return {"content": [{"type": "text", "text": f"替换成功"}]}
    return {"name": "edit", ..., "execute": execute}

# grep.py — 内容搜索（自动检测 rg/grep）
def create_grep_tool(executor):
    async def execute(tool_call_id, args, signal=None):
        use_rg = (await executor.exec("command -v rg", ...)).stdout.strip() == "rg"
        cmd = f"rg -n {pattern} {path}" if use_rg else f"grep -rn {pattern} {path}"
        result = await executor.exec(cmd + " | head -51", {"signal": signal})
        return {"content": [{"type": "text", "text": result.stdout or "(无匹配)"}]}
    return {"name": "grep", ..., "execute": execute}

# glob_.py — 文件名模式搜索
def create_glob_tool(executor):
    async def execute(tool_call_id, args, signal=None):
        cmd = f"find {path} -name '{pattern}' -not -path '*/node_modules/*' -not -path '*/.git/*' | head -51"
        result = await executor.exec(cmd, {"signal": signal})
        return {"content": [{"type": "text", "text": result.stdout or "无匹配"}]}
    return {"name": "glob", ..., "execute": execute}

# ls.py — 目录列表
def create_ls_tool(executor):
    async def execute(tool_call_id, args, signal=None):
        has_tree = (await executor.exec("command -v tree", ...)).stdout.strip() == "yes"
        if has_tree and depth > 0:
            cmd = f"tree -L {depth} -I 'node_modules|.git|.venv|__pycache__' {path}"
        elif depth > 0:
            cmd = f"find {path} -maxdepth {depth} -not -path '*/node_modules/*' -not -path '*/.git/*' | sort"
        else:
            cmd = f"ls -lhFA {path}"
        result = await executor.exec(cmd, {"signal": signal})
        return {"content": [{"type": "text", "text": result.stdout or "(空目录)"}]}
    return {"name": "ls", ..., "execute": execute}

# attach.py — 文件上传到 Slack（全局 _upload_fn 由 AgentRunner.run() 注入）
_upload_fn = None
def create_attach_tool():
    async def execute(tool_call_id, args, signal=None):
        await _upload_fn(args["path"], args.get("title"))
        return {"content": [{"type": "text", "text": f"已附加: {path}"}]}
    return {"name": "attach", ..., "execute": execute}
```

### 5. 沙箱执行层

**`src/sandbox.py`** — 命令执行的抽象层，支持两种模式：

#### HostExecutor

直接在宿主机执行命令：

```python
executor = HostExecutor()
result = await executor.exec("ls -la", {"timeout": 30, "signal": signal})
```

功能：
- 跨平台支持（Windows `shell=True` 兼容）
- 超时自动 kill 进程树
- AbortSignal 支持
- stdout/stderr 截断（10MB 上限）
- `get_workspace_path()` 返回实际路径

#### DockerExecutor

通过 `docker exec` 在容器内执行：

```python
executor = DockerExecutor("eriClaw-sandbox")
result = await executor.exec("ls -la")
```

功能：
- 所有命令委托给 HostExecutor（包装 `docker exec` 命令）
- `get_workspace_path()` 返回 `/workspace`
- 启动时验证容器存在且正在运行

**核心源码** (`src/sandbox.py`):

```python
# HostExecutor — 宿主机直接执行
class HostExecutor:
    async def exec(self, command, options=None):
        timeout = (options or {}).get("timeout")
        signal = (options or {}).get("signal")
        proc = await asyncio.create_subprocess_shell(
            command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True if sys.platform != "win32" else False,
        )
        try:
            async with asyncio.timeout(timeout) if timeout else _no_timeout():
                stdout, stderr = await proc.communicate()
        except asyncio.TimeoutError:
            _kill_process_tree(proc)   # 跨平台进程树终止
            raise
        return ExecResult(stdout.decode(), stderr.decode(), proc.returncode)

# DockerExecutor — 委托给 HostExecutor
class DockerExecutor:
    def __init__(self, container): self.container = container
    async def exec(self, command, options=None):
        cmd = f"docker exec {self.container} sh -c '{_shell_escape(command)}'"
        return await HostExecutor().exec(cmd, options)

# 跨平台进程树终止
def _kill_process_tree(proc):
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)])
    else:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
```

### 6. Slack 上下文管理

**`src/slack_context.py`** — `create_slack_context(channel, web_client)`

管理单条 Slack 消息的实时更新，使用 **asyncio Future chain** 保证更新顺序：（**Future chain** = **把一个异步操作的完成结果，传递给下一个异步操作**。）

```python
ctx = create_slack_context(channel, web_client)
await ctx["respond"]("_Thinking..._")       # 追加内容到主消息
await ctx["replace_message"]("新内容")       # 替换主消息
await ctx["respond_in_thread"]("线程回复")   # 在线程中回复
await ctx["set_working"](False)             # 移除工作指示器
await ctx["delete_message"]()               # 删除消息
await ctx["flush"]()                        # 等待所有更新完成
```

**顺序链机制：**

```
每个操作（respond/replace_message 等）都链式追加到 update_chain。
即使多个操作同时发出，也会按调用顺序串行执行。
工作指示器 " ..." 在 is_working=True 时自动附加到消息末尾。
```

### 7. 会话与持久化

![image-20260602125312626](C:\Users\wbr\AppData\Roaming\Typora\typora-user-images\image-20260602125312626.png)

#### SessionManager (`src/session.py`)

将消息持久化到 `context.jsonl`（JSON Lines 格式）：

```python
sm = SessionManager.create(channel_dir)
# 或
sm = SessionManager.open(context_file, channel_dir)

sm.append_message(message)               # 追加消息
sm.get_messages()                        # 获取所有消息
sm.build_session_context()               # 构建 LLM 上下文
```

#### AuthStorage

API Key 持久化到 JSON 文件，默认由 `AgentManager.init()` 创建在用户 home 目录下的 `.pi/eriClaw/auth.json`（Windows: `C:\Users\<用户名>\.pi\eriClaw\auth.json`）：

```python
auth = AuthStorage.create("~/.pi/eriClaw/auth.json")
await auth.get_api_key("anthropic")  # 优先检查 ANTHROPIC_API_KEY 环境变量
auth.set_api_key("anthropic", "sk-...")
```

#### SettingsManager

设置持久化到 `settings.json`：

```python
settings = SettingsManager(settings_path)
settings.get("key", default_value)
settings.set("key", value)
```

#### ChannelStore (`src/store.py`)

附件下载 + `log.jsonl` 持久化：

```python
store = ChannelStore(working_dir)
await store.download_attachments(files, bot_token, channel_id, ts)
store.sync_log_message(channel_id, entry)
store.read_logs(channel_id)
```

### 8. 文件事件系统

**`src/events.py`** — 通过监控 `data/events/` 目录中的 JSON 文件实现事件调度：

文件事件系统是一个外部信号通道——让 Agent 能通过创建 JSON 文件来给自己定闹钟，也允许外部脚本/webhook    
  通过写文件来触发 Agent。 
                                                                                                         
  三种事件类型：                                                                                                                                                                          
  events/                                                                                                
  ├── health_check.json   →  {"type": "periodic", "channelId": "C123", "text": "检查服务状态",
  "schedule": "0 9 * * 1-5"}
  ├── deploy_hook.json    →  {"type": "immediate", "channelId": "C123", "text": "部署完成，检查日志"}
  └── reminder.json       →  {"type": "one-shot",   "channelId": "C123", "text": "记得发周报", "at":
  "2026-06-03T18:00:00+08:00"}



  执行流程：

  外部写入 events/xxx.json
          ↓
  EventsWatcher 扫描到新文件 → _parse_event() 校验格式
          ↓
      ┌─── immediate ───→ 立即 _execute()
      ├─── one-shot  ───→ asyncio.sleep(到时间) → _execute()
      └─── periodic  ───→ croniter 计算下次 → sleep → _execute() → 循环
          ↓
  _execute() → 构造合成消息 "[EVENT:file:type] text"
             → 入队到 ChannelQueue
             → AgentRunner 收到后像普通用户消息一样处理



  核心设计意图：

  1. Agent 自调度：Agent 可以通过 write 工具创建 periodic 事件来给自己设定期任务（比如每天早上检查服务）

  2. 外部触发：CI/CD 脚本、webhook、cron job 等外部系统只需写 JSON 文件就能唤醒 Agent，不需要额外 API

  3. 解耦：外部系统只需知道文件格式，不需要了解 Slack API、LLM 配置等内部细节

  4. 天然持久化：用文件系统做事件存储，重启不会丢事件，periodic 事件重启后重新计算下次触发时间

     

**事件文件格式：**

```json
// immediate — 立即可触发一次
{"type":"immediate","channelId":"C123","text":"消息"}

// one-shot — 指定时间触发一次
{"type":"one-shot","channelId":"C123","text":"消息","at":"2025-12-15T09:00:00+08:00"}

// periodic — 按 cron 调度
{"type":"periodic","channelId":"C123","text":"消息","schedule":"0 9 * * 1-5","timezone":"Asia/Shanghai"}
```

**三种事件类型：**

| 类型 | 行为 | 文件生命周期 |
|------|------|------------|
| `immediate` | 创建后立即执行 | 执行后删除 |
| `one-shot` | 到达指定时间执行 | 执行后删除 |
| `periodic` | 按 cron 调度重复执行 | 保留（不删除） |

**实现细节：**

- 使用 `pathlib.Path.stat()` 轮询监控目录变更
- 100ms 防抖处理
- 最大 3 次重试解析
- `startTime` 机制防止启动时误执行旧文件
- 队列满（>5）时丢弃事件

---

## 配置与环境变量

### LLM 配置

| 变量 | 说明 | 默认值 |
|------|------|--------|
| `ANTHROPIC_API_KEY` | Anthropic-compatible API Key | — |
| `ANTHROPIC_MODEL_ID` | 模型 ID（旧） | `MiniMax-M2.7` |
| `ANTHROPIC_BASE_URL` | API 地址（旧） | `https://api.anthropic.com` |
| `LLM_MODEL_ID` | 模型 ID | `MiniMax-M2.7` |
| `LLM_BASE_URL` | API 地址 | `https://api.anthropic.com` |
| `LLM_PROVIDER` | Provider 名 | `anthropic` |
| `LLM_API` | API 协议 | `anthropic-messages` |
| `LLM_CONTEXT_WINDOW` | 上下文窗口大小 | `128000` |
| `LLM_MAX_TOKENS` | 最大输出 token | `8192` |
| `LLM_REASONING` | 启用 reasoning | `false` |

> `LLM_*` 变量优先级高于 `ANTHROPIC_*`，两者可并存。

### Slack 配置

| 变量 | 说明 | 获取方式 |
|------|------|---------|
| `SLACK_BOT_TOKEN` | Bot Token (`xoxb-...`) | Slack App → OAuth & Permissions |
| `SLACK_APP_TOKEN` | App-Level Token (`xapp-...`) | Slack App → Basic Info → App-Level Tokens |

### 其他

| 变量 | 说明 | 默认值 |
|------|------|--------|
| `PORT` | HTTP 端口（预留） | `3000` |

---

## 部署与运行

### 开发模式

```bash
python -m eri [data-dir] [--sandbox host|docker:<容器>]
```

### 生产运行

```bash
# 直接后台运行
nohup python -m eri > eri.log 2>&1 &

# 使用 systemd（Linux）
# 参见 ericlaw.service 示例
```

### CLI 参数

| 参数 | 说明 | 示例 |
|------|------|------|
| `[data-dir]` | 工作数据目录 | `./my-data` |
| `--sandbox host` | 宿主机模式（默认） | `--sandbox host` |
| `--sandbox docker:<容器>` | Docker 容器模式 | `--sandbox docker:eriClaw-sandbox` |

---

## 扩展指南

### 添加新的 LLM Provider

1. 在 `src/llm/providers/` 下创建 Provider 文件：

```python
# src/llm/providers/openai.py
from typing import AsyncGenerator

async def _stream(model, context, options=None):
    # 实现流式接口
    # yield {"type": "start", "partial": ...}
    # yield {"type": "text_delta", "contentIndex": 0, "delta": "...", "partial": ...}
    # yield {"type": "done", "reason": "...", "message": ...}
    ...
    yield  # type: ignore

async def _complete(model, context, options=None):
    # 实现非流式接口
    # return {"role": "assistant", "content": [...], ...}
    ...

openai_provider = {
    "name": "openai",
    "api": "openai-chat",  # 唯一 API 标识
    "match": lambda model: model.get("api") == "openai-chat",
    "stream": _stream,
    "complete": _complete,
}
```

2. 在 `provider_registry.py` 中注册：

```python
from src.llm.providers.openai import openai_provider
register_provider(openai_provider)
```

3. 配置环境变量：（旧配置依然存在）

```env
LLM_PROVIDER=openai
LLM_API=openai-chat
LLM_MODEL_ID=gpt-4
LLM_BASE_URL=https://api.openai.com/v1
```

### 添加新工具

在 `src/tools/` 下创建工具文件：

```python
# src/tools/my_tool.py
async def _execute(tool_call_id, args, signal, executor):
    result = await executor.exec("命令", {"signal": signal})
    return {"content": [{"type": "text", "text": result.stdout}]}


def create_my_tool(executor):
    return {
        "name": "my_tool",
        "label": "my_tool",
        "description": "工具描述",
        "parameters": {
            "type": "object",
            "properties": { /* JSON Schema 格式 */ },
            "required": [],
        },
        "execute": lambda tool_call_id, args, signal: _execute(tool_call_id, args, signal, executor),
    }
```

在 `tools/__init__.py` 中添加：

```python
from src.tools.my_tool import create_my_tool

def create_eri_tools(executor):
    return [
        # ... 现有工具
        create_my_tool(executor),
    ]
```

### 添加新的事件类型

在 `EventsWatcher.parseEvent()` 和事件处理分支中添加新的 `case`。



### ADR-4: asyncio Future Chain 保证 Slack 消息顺序

- **原因**：Slack API 对同一消息的并发更新会导致时序错乱

- **替代方案**：消息锁、队列

- **权衡**：简单可靠，但长链可能造成轻微延迟

  Slack 消息特点：

  - 同一消息可以被 **更新（update）多次**，比如流式推送 token
  - 如果同时有多个异步操作去 update 一条消息，会出现：

  ```
  # 正确顺序
  msg1 → msg2 → msg3
  
  # 并发更新导致错乱
  msg2 → msg1 → msg3
  ```

  视觉上用户看到**跳跃、重复、内容覆盖**。

  ### (A) 消息锁（Lock）

  - 给每条消息或者每个频道加锁
  - 更新消息前先 `await lock.acquire()`
  - 更新完成后 `lock.release()`

  ```py
  import asyncio
  
  channel_lock = asyncio.Lock()
  
  async def update_msg(msg_id, content):
      async with channel_lock:
          await slack_api.update(msg_id, content)
  ```

  优点：

  - 简单
  - 保证同一时间只有一个更新在跑

  缺点：

  - 多条消息依赖同一个锁 → 队列排队 → 轻微延迟
  - 如果锁被长任务占用 → 后续消息等待

  ------

  ### (B) 消息队列（Queue）

  - 每个频道维护一个 **asyncio.Queue**
  - 所有消息更新请求先入队
  - 一个 worker 顺序取出队列执行

  ```py
  queue = asyncio.Queue()
  
  async def worker():
      while True:
          msg_update = await queue.get()
          await slack_api.update(msg_update.id, msg_update.content)
          queue.task_done()
  
  # 入队
  await queue.put(msg_update)
  ```

  优点：

  - 顺序严格
  - 易于扩展多 worker（不同频道独立队列）
  - 可以做限流、去重

  缺点：

  - 如果队列长 → 轻微延迟
  - 队列阻塞会积压任务

  ## asyncio Future Chain

  - ### (1) Future

    - **Future = “一个还没完成，但未来会有结果的异步占位对象”**
    - 可以手动创建，也可以由 coroutine 自动生成
    - 状态：`pending` → `done` → `result()` 或 `exception()`

    ### (2) Coroutine

    - `async def` 函数返回 **coroutine object**
    - 可以被 `await` → 包装成 Future 执行

    ### （3）Future Chain 的机制

    **Future Chain = 异步任务依赖链**

    核心思路：

    1. 每个异步操作都是一个 Future
    2. 下一个异步操作的执行 **依赖上一个 Future 完成**
    3. 链式连接，保证执行顺序

    ### 手动链式回调

    ```py
    import asyncio
    
    loop = asyncio.get_event_loop()
    
    fut1 = loop.create_future()
    fut2 = loop.create_future()
    
    def step2_callback(fut):
        # fut1完成后触发 fut2
        fut2.set_result(fut.result() + 1)
    
    fut1.add_done_callback(step2_callback)
    
    # 触发第一个Future
    fut1.set_result(10)
    print(fut2.result())  # 11
    ```

    - `fut2` **挂在** `fut1` 上
    - `fut1`完成 → `fut2`回调 → 顺序保证

    ------

    ### 用 async/await 链式写法

    ```py
    import asyncio
    
    async def step1():
        await asyncio.sleep(1)
        return "Hello"
    
    async def step2(msg):
        await asyncio.sleep(1)
        return msg + " World"
    
    async def main():
        res1 = await step1()   # 等待 step1 完成
        res2 = await step2(res1)  # step2 等待 step1
        print(res2)
    
    asyncio.run(main())
    ```

    - `await` 本质上是 **等待上一个 Future 完成**
    - 自动形成 Future Chain

    ------

    ## 3. Future Chain 与 Slack 消息顺序

    ### 问题：

    Slack **同一消息的并发更新会错乱**。

    ```
    # 并发更新导致顺序错乱
    msg_update1 → msg_update3 → msg_update2
    ```

    ------

    ### 解决方案：Future Chain

    每条消息更新是一个 Future：

    ```py
    last_future = None
    
    async def send_update(msg_id, content):
        nonlocal last_future
        if last_future:
            await last_future  # 等待前一条完成
        fut = asyncio.create_task(slack_api.update(msg_id, content))
        last_future = fut
        return fut
    ```

    - `msg2_update` 会 **await msg1_update**
    - `msg3_update` 会 **await msg2_update**
    - **顺序自然保证**

    流程图：

    ```
    msg1_update_future ──> msg2_update_future ──> msg3_update_future
             done                done                  done
    ```

    - 前一个完成 → 下一个触发
    - Slack 不会收到并发更新 → 消息顺序正确

    ------

    ## 4. Future Chain 的特性

    | 特性     | 描述                                            |
    | -------- | ----------------------------------------------- |
    | 顺序保证 | 链式依赖 → 前一个完成才触发下一个               |
    | 异步     | 不阻塞事件循环，只阻塞链内任务                  |
    | 可组合   | 可用 `gather`/`wait` 或队列扩展为更复杂的流式链 |
    | 灵活     | 可按频道/消息/线程维度单独维护 Future Chain     |

  | 方法         | 优点                           | 缺点                                          |
  | ------------ | ------------------------------ | --------------------------------------------- |
  | Lock         | 简单、可靠                     | 长任务阻塞后续更新                            |
  | Queue        | 顺序严格、易扩展               | 长队列会延迟、可能占用内存                    |
  | Future Chain | 自动链式依赖、自然 async/await | 链太长 → 轻微延迟；复杂链管理可能增加调试成本 |

### ADR-7: 工具通过 Executor 抽象执行环境

- **原因**：统一 host 和 Docker 的执行接口
- **模式**：工厂模式 + 策略模式
- **影响**：所有工具不直接执行命令，而是通过 `executor.exec()`

**代码结构：**

```
sandbox.py                  tools/
  create_executor(config)     ├── bash.py    → executor.exec(cmd)
    ├─ HostExecutor           ├── read.py    → executor.exec("cat ...")
    └─ DockerExecutor         ├── write.py   → executor.exec("printf ...")
                              ├── edit.py    → executor.exec(...)
                              ├── grep.py    → executor.exec("rg ...")
                              ├── glob_.py   → executor.exec("find ...")
                              ├── ls.py      → executor.exec("ls ...")
                              └── attach.py  → ❌ 不走 executor（直接调 Slack API）
```

**策略模式：同样的接口，不同的执行逻辑**

```python
# HostExecutor —— 直接跑 shell
await executor.exec("ls -la")
# → asyncio.create_subprocess_shell("ls -la")

# DockerExecutor —— 套一层 docker exec
await executor.exec("ls -la")
# → asyncio.create_subprocess_shell("docker exec container sh -c 'ls -la'")
```

两个类都实现了 `exec()`，但做的事不一样。**调用方（工具）不需要知道**。

**工厂模式：根据配置选策略**

```python
executor = create_executor({"type": "host"})        # 本机执行
executor = create_executor({"type": "docker", "container": "mybox"})  # 容器执行
```

**依赖注入：工具不关心执行环境**

```python
def create_eri_tools(executor):         # executor 从外部注入
    return [
        create_bash_tool(executor),     # 所有工具共享同一个 executor 实例
        create_read_tool(executor),
        ...
    ]
```

**收益对比：**

| 场景 | 没有抽象层 | 有抽象层 |
|------|-----------|---------|
| 从 host 切到 docker | 改 7 个工具文件 | 改 1 行配置（`--sandbox docker:xxx`） |
| 给所有命令加超时 | 改 7 处 | 改 1 处（HostExecutor） |
| 进程树杀（taskkill/killpg） | 每个工具自己处理 | 统一在 HostExecutor |
| 单元测试 mock 命令执行 | 难（到处是 subprocess） | 注入 MockExecutor |
| 输出截断（10MB） | 每个工具自己截 | HostExecutor 统一截 |

**本质**：把「执行什么命令」和「在哪执行」两个问题解耦。工具只管说"帮我跑这条命令"，Executor 决定是在本机跑、在容器跑、还是将来在远端跑。
