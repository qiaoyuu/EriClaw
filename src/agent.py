"""
AgentRunner & AgentManager

AgentRunner — 管理单个频道的 agent 会话
AgentManager — 管理所有频道的 AgentRunner
"""

import json
import os
from pathlib import Path

from src.agent_core import Agent, convert_to_llm
from src.llm.client import complete
from src.memory import MemoryManager
from src.skills import SkillManager
from src.log import info, warn as log_warn
from src.prompt import build_system_prompt
from src.sandbox import create_executor, validate_sandbox
from src.session import AuthStorage, SessionManager, SettingsManager
from src.tools import create_eri_tools, set_upload_function, create_history_tool, create_skill_tool

from src.slack_context import create_slack_context

__all__ = ["create_slack_context", "AgentManager", "sync_log_to_session_manager"]


# ── Model 工厂 ──

def create_model() -> dict:
    model_id = os.environ.get("LLM_MODEL_ID") or os.environ.get("ANTHROPIC_MODEL_ID") or "MiniMax-M2.7"
    base_url = os.environ.get("LLM_BASE_URL") or os.environ.get("ANTHROPIC_BASE_URL") or "https://api.anthropic.com"
    provider = os.environ.get("LLM_PROVIDER", "anthropic")
    api = os.environ.get("LLM_API", "anthropic-messages")
    context_window = int(os.environ.get("LLM_CONTEXT_WINDOW", "128000"))
    max_tokens = int(os.environ.get("LLM_MAX_TOKENS", "8192"))

    return {
        "id": model_id,
        "name": model_id,
        "provider": provider,
        "api": api,
        "baseUrl": base_url,
        "reasoning": os.environ.get("LLM_REASONING", "false").lower() == "true",
        "input": ["text"],
        "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
        "contextWindow": context_window,
        "maxTokens": max_tokens,
    }


# ── API Key 获取 ──

async def get_anthropic_api_key(auth_storage: AuthStorage) -> str:
    key = await auth_storage.get_api_key("anthropic")
    if not key:
        env_key = os.environ.get("ANTHROPIC_API_KEY")
        if env_key:
            return env_key
        raise ValueError("未找到 Anthropic API Key。\n\n在 .env 中设置 ANTHROPIC_API_KEY")
    return key


# ── 日志消息同步 ──

def sync_log_to_session_manager(session_manager: SessionManager, channel_dir: str, exclude_slack_ts: str | None = None) -> int:
    log_file = os.path.join(channel_dir, "log.jsonl")
    if not os.path.exists(log_file):
        return 0

    existing_messages: set = set()
    for entry in session_manager.get_entries():
        if entry.get("type") == "message":
            msg = entry.get("message") or entry
            if msg.get("role") == "user" and msg.get("content") is not None:
                content = msg["content"]
                if isinstance(content, str):
                    normalized = content
                elif isinstance(content, list):
                    texts = [c.get("text", "") for c in content if c.get("type") == "text"]
                    normalized = " ".join(texts)
                else:
                    continue

                normalized = normalized.split("\n\n<attachments>")[0]
                existing_messages.add(normalized)

    log_content = Path(log_file).read_text("utf-8")
    log_lines = [l for l in log_content.strip().split("\n") if l]

    new_messages = []

    for line in log_lines:
        try:
            log_msg = json.loads(line)
            if not log_msg.get("ts") or not log_msg.get("date"):
                continue
            if exclude_slack_ts and log_msg["ts"] == exclude_slack_ts:
                continue
            if log_msg.get("isBot"):
                continue

            user_name = log_msg.get("userName") or log_msg.get("user") or "unknown"
            message_text = f"[{user_name}]: {log_msg.get('text', '')}"
            if message_text in existing_messages:
                continue

            msg_time = int(
                datetime.fromisoformat(log_msg["date"]).timestamp() * 1000
                if isinstance(log_msg["date"], str)
                else log_msg["date"]
            )

            new_messages.append({
                "timestamp": msg_time,
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": message_text}],
                    "timestamp": msg_time,
                },
            })
            existing_messages.add(message_text)
        except Exception:
            pass

    if not new_messages:
        return 0

    new_messages.sort(key=lambda x: x["timestamp"])
    for entry in new_messages:
        session_manager.append_message(entry["message"])

    return len(new_messages)


from datetime import datetime


# ── AgentRunner ──

class AgentRunner:
    def __init__(self, channel_id: str, working_dir: str, model: dict, auth_storage: AuthStorage, executor):
        self.channel_id = channel_id
        self.working_dir = working_dir
        self.model = model
        self.auth_storage = auth_storage
        self.executor = executor
        self.session = None
        self.running = False
        self._agent = None
        self._session_manager = None
        self._current_user: str = ""
        # 外部注入的用户/频道缓存
        self.channels: list[dict] = []
        self.users: list[dict] = []

    # ── MEMORY.md 读取 ──

    def clear_session(self) -> None:
        """清空 agent 消息和 context.jsonl"""
        if self._agent:
            self._agent.messages.clear()
        self._clear_context_file()
        # 重建 SessionManager
        channel_dir = os.path.join(self.working_dir, self.channel_id)
        self._session_manager = SessionManager.create(channel_dir)

    def _read_memory(self) -> str:
        parts = []

        # Workspace 级记忆
        workspace_memory = os.path.join(self.working_dir, "MEMORY.md")
        if os.path.exists(workspace_memory):
            try:
                content = Path(workspace_memory).read_text("utf-8").strip()
                if content:
                    parts.append(f"### Workspace 级记忆\n{content}")
            except Exception as e:
                log_warn("读取 workspace 记忆失败", str(e))

        # 频道级记忆
        channel_memory = os.path.join(self.working_dir, self.channel_id, "MEMORY.md")
        if os.path.exists(channel_memory):
            try:
                content = Path(channel_memory).read_text("utf-8").strip()
                if content:
                    parts.append(f"### 频道级记忆\n{content}")
            except Exception as e:
                log_warn("读取频道记忆失败", str(e))

        if not parts:
            return "（尚无记忆）"

        return "\n\n".join(parts)

    # ── 审计日志 ──

    async def _write_audit_log(self, tool_name: str, tool_call_id: str, args: dict, is_error: bool) -> None:
        """记录工具调用到审计日志 audit.jsonl"""
        channel_dir = os.path.join(self.working_dir, self.channel_id)
        audit_path = Path(channel_dir) / "audit.jsonl"
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "channelId": self.channel_id,
            "user": self._current_user,
            "toolName": tool_name,
            "toolCallId": tool_call_id,
            "args": args,
            "isError": is_error,
        }
        try:
            with open(audit_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception as e:
            log_warn("写入审计日志失败", str(e))

    async def ensure_session(self):
        if self.session:
            return

        channel_dir = os.path.join(self.working_dir, self.channel_id)
        Path(channel_dir).mkdir(parents=True, exist_ok=True)

        context_file = os.path.join(channel_dir, "context.jsonl")
        if os.path.exists(context_file):
            session_manager = SessionManager.open(context_file, channel_dir)
        else:
            session_manager = SessionManager.create(channel_dir)

        tools = create_eri_tools(self.executor)

        memory_manager = MemoryManager(channel_dir)
        tools.append(create_history_tool(memory_manager))

        skill_manager = SkillManager(os.path.join(self.working_dir, "skills"), self.executor)
        tools.append(create_skill_tool(skill_manager))

        agent = Agent({
            "initialState": {
                "systemPrompt": "",
                "model": self.model,
                "tools": tools,
            },
            "getApiKey": lambda provider: get_anthropic_api_key(self.auth_storage),
            "memoryManager": memory_manager,
            "auditLog": self._write_audit_log,
        })

        loaded_session = session_manager.build_session_context()
        if loaded_session.get("messages") and len(loaded_session["messages"]) > 0:
            agent.messages = loaded_session["messages"]
            info(f"[{self.channel_id}] 从 context.jsonl 加载了 {len(loaded_session['messages'])} 条消息")

        workspace_settings_dir = os.path.join(self.working_dir, "..", "workspace")
        Path(workspace_settings_dir).mkdir(parents=True, exist_ok=True)
        settings_manager = SettingsManager(os.path.join(workspace_settings_dir, "settings.json"))

        self._session_manager = session_manager
        self._agent = agent
        self.session = {"agent": agent, "settingsManager": settings_manager}
        info(f"Session 就绪: {channel_dir}")

    async def run(self, user_message: str, ctx, exclude_slack_ts: str | None = None, user: str = "") -> str:
        if self.running:
            raise RuntimeError("Already running")
        self.running = True
        self._current_user = user

        try:
            await self.ensure_session()

            channel_dir = os.path.join(self.working_dir, self.channel_id)

            # 设 CWD 到频道目录，使 LLM 能直接用文件名访问频道文件
            if hasattr(self.executor, 'cwd'):
                self.executor.cwd = channel_dir

            workspace_path = (
                self.executor.get_workspace_path(os.path.dirname(channel_dir.rstrip(os.sep)))
                if hasattr(self.executor, "get_workspace_path")
                else self.working_dir
            )

            # 读取记忆
            memory = self._read_memory()
            info(f"[{self.channel_id}] 记忆: {len(memory)} 字符")

            # 构建 system prompt（精简版，不含频道/用户映射）
            self._agent.system_prompt = build_system_prompt(
                workspace_path, self.channel_id,
                memory=memory,
            )

            # 设置上传函数（attach 工具）
            set_upload_function(lambda file_path, title=None: asyncio.ensure_future(
                ctx.get("upload_file", _noop_async)(file_path, title)
            ))

            synced = sync_log_to_session_manager(self._session_manager, channel_dir, exclude_slack_ts)
            if synced > 0:
                info(f"[{self.channel_id}] 从 log.jsonl 同步了 {synced} 条消息")
                reloaded = self._session_manager.build_session_context()
                if reloaded.get("messages") and len(reloaded["messages"]) > 0:
                    self._agent.messages = reloaded["messages"]

            unsubscribe = self._agent.subscribe(lambda event: self._handle_event(event, ctx))

            try:
                await self._agent.prompt(user_message)
                await ctx["flush"]()
            finally:
                unsubscribe()

            messages = self._agent.messages
            last_assistant = None
            for m in reversed(messages):
                if m.get("role") == "assistant":
                    last_assistant = m
                    break

            return _extract_text(last_assistant) if last_assistant else ""
        finally:
            self.running = False
            # 将完整消息状态持久化到 context.jsonl
            if self._agent and self._session_manager:
                self._session_manager.save_messages(self._agent.messages)

    def _handle_event(self, event: dict, ctx) -> None:
        import asyncio
        etype = event.get("type", "")

        if etype == "tool_execution_start":
            label = (event.get("args") or {}).get("label", event.get("toolName", ""))
            info(f"  -> {event.get('toolName')}: {label}")
            asyncio.ensure_future(ctx["respond"](f"_-> {event.get('toolName')}: {label}_"))

        elif etype == "tool_execution_end":
            result_str = _extract_tool_result(event.get("result"))
            status = "ERR" if event.get("isError") else "OK"
            info(f"  {status} {event.get('toolName')}")

            asyncio.ensure_future(ctx["respond_in_thread"](
                f"*{status} {event.get('toolName')}*\n```\n{_truncate(result_str, 1500)}\n```"
            ))

            if event.get("isError"):
                asyncio.ensure_future(ctx["respond"](f"_Error: {_truncate(result_str, 200)}_"))

        elif etype == "compaction_start":
            info("上下文压缩开始")
            asyncio.ensure_future(ctx["respond"]("_正在压缩上下文..._"))

        elif etype == "compaction_end":
            saved = event.get("tokensBefore", 0) - event.get("tokensAfter", 0)
            info(f"上下文压缩完成 (节省 {saved} tokens)")
            # 持久化已交由 _compact_if_needed 中的 MemoryManager 处理
            # 不向用户展示压缩摘要，只删除"正在压缩..."提示
            asyncio.ensure_future(ctx["delete_message"]())

    def abort(self) -> None:
        if self._agent:
            self._agent.abort()


# ── AgentManager ──

class AgentManager:
    def __init__(self, working_dir: str, sandbox_config: dict | None = None):
        self.working_dir = working_dir
        self.sandbox_config = sandbox_config or {"type": "host"}
        self.channels: dict[str, AgentRunner] = {}
        self.model = create_model()
        self.auth_storage = None
        self.executor = None

    async def init(self) -> None:
        info(f"模型: {self.model.get('provider')}/{self.model.get('id')}")
        if self.model.get("baseUrl"):
            info(f"  API: {self.model['baseUrl']}")

        await validate_sandbox(self.sandbox_config)
        self.executor = create_executor(self.sandbox_config, cwd=self.working_dir)

        auth_dir = os.path.join(os.path.expanduser("~"), ".pi", "eriClaw")
        Path(auth_dir).mkdir(parents=True, exist_ok=True)
        self.auth_storage = AuthStorage.create(os.path.join(auth_dir, "auth.json"))

        info(f"eriClaw agent 初始化完成 (sandbox: {self.sandbox_config.get('type')})")

    def get_channel(self, channel_id: str) -> AgentRunner:
        if channel_id not in self.channels:
            self.channels[channel_id] = AgentRunner(
                channel_id,
                self.working_dir,
                self.model,
                self.auth_storage,
                self.executor,
            )
        return self.channels[channel_id]

    def is_running(self, channel_id: str) -> bool:
        runner = self.channels.get(channel_id)
        return runner.running if runner else False

    def abort(self, channel_id: str) -> None:
        runner = self.channels.get(channel_id)
        if runner:
            runner.abort()


# ── Helpers ──

async def _noop_async(*args, **kwargs):
    pass


def _extract_text(msg: dict | None) -> str:
    if not msg or not msg.get("content"):
        return ""
    content = msg["content"]
    if isinstance(content, str):
        return _strip_internal_tags(content)
    if isinstance(content, list):
        texts = [c.get("text", "") for c in content if c.get("type") == "text"]
        return _strip_internal_tags("\n".join(texts))
    return ""


def _strip_internal_tags(text: str) -> str:
    """移除模型内部的 <think> 标签及内容，以及纯 markdown 表格行"""
    import re
    # 去掉 <think>...</think> 整个块
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL)
    # 去掉独立的 <think> 或 </think>（没有配对的情况）
    text = re.sub(r"</?think>", "", text)
    return text.strip()


def _extract_tool_result(result) -> str:
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        content = result.get("content", [])
        if isinstance(content, list):
            texts = [c.get("text", "") for c in content if c.get("type") == "text"]
            return "\n".join(texts)
        if isinstance(content, str):
            return content
        return json.dumps(result)
    return str(result or "")


def _truncate(text: str, max_len: int) -> str:
    if not text or len(text) <= max_len:
        return text or ""
    return text[:max_len - 3] + "..."


def _format_tokens(n: int) -> str:
    if n >= 1000:
        return f"{n / 1000:.1f}k"
    return str(n)
