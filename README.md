# eriClaw

eriClaw 是一个自研的 AI 编程助手，集成在 Slack 中，通过 DM 或 @提及 交互。基于 Python asyncio 构建。

## 快速开始

```bash
# 安装依赖
uv sync

# 配置环境变量
cp .env.example .env
# 编辑 .env 填入 Slack/LLM 配置

# 启动（宿主机模式）
python -m eri

# 启动（Docker 沙箱模式）
python -m eri --sandbox docker:eriClaw-sandbox
```

## 环境变量

| 变量 | 说明 | 默认值 |
|------|------|--------|
| `SLACK_BOT_TOKEN` | Slack Bot Token | — |
| `SLACK_APP_TOKEN` | Slack App-Level Token | — |
| `LLM_MODEL_ID` | 模型 ID | `MiniMax-M2.7` |
| `LLM_BASE_URL` | API 地址 | `https://api.anthropic.com` |
| `LLM_PROVIDER` | Provider 名 | `anthropic` |
| `LLM_API` | API 协议 | `anthropic-messages` |
| `LLM_CONTEXT_WINDOW` | 上下文窗口 | `128000` |
| `LLM_MAX_TOKENS` | 最大输出 token | `8192` |
| `LLM_REASONING` | 启用 reasoning | `false` |

## 目录结构

```
src/
├── __main__.py       # 入口：Slack 连接、事件分发
├── agent.py          # AgentManager & AgentRunner
├── agent_core.py     # Agent 核心：主循环、工具执行、上下文压缩
├── prompt.py         # System prompt 构建
├── events.py         # 文件事件系统
├── slack_context.py  # Slack 消息更新
├── store.py          # 持久化
├── session.py        # 会话管理
├── sandbox.py        # 执行器抽象（Host / Docker）
├── log.py            # 日志工具
├── memory.py         # 两层记忆系统（MEMORY.md + HISTORY.md）
├── safety.py         # 敏感信息脱敏 SensitiveMask
├── skills.py         # Skills 自扩展系统 SkillManager
├── llm/              # LLM 抽象层
│   ├── client.py
│   ├── provider_registry.py
│   ├── types.py
│   └── providers/
│       └── anthropic.py
└── tools/            # 工具（bash, read, write, edit, grep 等）
    ├── bash.py
    ├── read.py
    ├── write.py
    ├── edit.py
    ├── grep.py
    ├── glob_.py
    ├── ls.py
    ├── attach.py
    ├── history.py    # HISTORY.md 搜索工具
    └── skill.py      # run_skill 工具
tests/
└── test_smoke.py     # 冒烟测试（10 个用例）
```

## 架构要点

- **串行队列** — 每频道独立消息队列，频道内串行、频道间并行
- **上下文压缩** — Token 达 75% 时用 LLM 做摘要，自动提取长期记忆
- **工具结果截断** — 大文件/命令输出自动截断（3000 字符上限）
- **Executor 抽象** — 通过 `--sandbox host|docker:<容器>` 切换执行环境
- **事件系统** — 支持 immediate / one-shot / periodic 三种文件事件调度
- **持久化** — context.jsonl（会话）+ log.jsonl（日志）+ MEMORY.md（长期记忆）


```
