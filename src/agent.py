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
from src.memory.service import MemoryService
from src.skills import SkillManager
from src.log import info, warn as log_warn
from src.prompt import build_system_prompt
from src.sandbox import create_executor, validate_sandbox
from src.session import AuthStorage, SessionManager, SettingsManager
from src.tools import create_eri_tools, set_upload_function, create_history_tool, create_skill_tool, create_memory_tool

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
    """从 log.jsonl 同步新用户消息到 session（append-only）。

    返回同步的消息数。
    """
    log_file = os.path.join(channel_dir, "log.jsonl")
    if not os.path.exists(log_file):
        return 0

    # 获取 session 中已有的用户消息文本（去重用）
    existing_texts = session_manager.get_all_user_texts()

    log_content = Path(log_file).read_text("utf-8")
    log_lines = [l for l in log_content.strip().split("\n") if l]

    count = 0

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
            if message_text in existing_texts:
                continue

            msg_time = int(
                datetime.fromisoformat(log_msg["date"]).timestamp() * 1000
                if isinstance(log_msg["date"], str)
                else log_msg["date"]
            )

            message = {
                "role": "user",
                "content": [{"type": "text", "text": message_text}],
                "timestamp": msg_time,
            }
            session_manager.append_message(message)
            existing_texts.add(message_text)
            count += 1
        except Exception:
            pass

    return count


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
        """清空 agent 消息，重建 session 文件"""
        channel_dir = os.path.join(self.working_dir, self.channel_id)
        # 删除旧 session 文件，让 ensure_session 重建
        session_file = os.path.join(channel_dir, "session.jsonl")
        if os.path.exists(session_file):
            os.remove(session_file)
        self._session_manager = None
        self.session = None
        self._agent = None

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

        session_manager = SessionManager.open(channel_dir)

        tools = create_eri_tools(self.executor)

        memory_manager = MemoryManager(channel_dir)
        tools.append(create_history_tool(memory_manager))

        memory_service = MemoryService(channel_dir)
        tools.append(create_memory_tool(memory_service))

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
            "memoryService": memory_service,
            "auditLog": self._write_audit_log,
        })

        # 从 session 加载消息（含 seq）
        msgs, seqs = session_manager.build_session_messages()
        if msgs:
            agent.load_messages_with_seqs(msgs, seqs)
            info(f"[{self.channel_id}] 从 session.jsonl 加载了 {len(msgs)} 条消息")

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
                tools=self._agent.tools,
            )

            # 设置上传函数（attach 工具）
            set_upload_function(lambda file_path, title=None: asyncio.ensure_future(
                ctx.get("upload_file", _noop_async)(file_path, title)
            ))

            # 从 log.jsonl 同步新消息到 session
            synced = sync_log_to_session_manager(self._session_manager, channel_dir, exclude_slack_ts)
            if synced > 0:
                info(f"[{self.channel_id}] 从 log.jsonl 同步了 {synced} 条消息")
                # 重新从 session 加载消息（含新同步的 + 正确的 seq）
                msgs, seqs = self._session_manager.build_session_messages()
                if msgs:
                    self._agent.load_messages_with_seqs(msgs, seqs)

            unsubscribe = self._agent.subscribe(lambda event: self._handle_event(event, ctx))

            try:
                await self._agent.prompt(user_message)
                await ctx["flush"]()
            finally:
                unsubscribe()

            # 持久化本轮新增的消息（seq 为 None 的表示尚未写入 session）
            self._persist_new_messages()

            messages = self._agent.messages
            last_assistant = None
            for m in reversed(messages):
                if m.get("role") == "assistant":
                    last_assistant = m
                    break

            return _extract_text(last_assistant) if last_assistant else ""
        finally:
            self.running = False

    def _persist_new_messages(self) -> None:
        """将 agent 中新增的消息（seq=None）持久化到 session。"""
        if not self._agent or not self._session_manager:
            return
        msgs = self._agent.messages
        seqs = self._agent._message_seqs
        if len(msgs) != len(seqs):
            return
        persisted = 0
        for i, (msg, seq) in enumerate(zip(msgs, seqs)):
            if seq is None and msg.get("role") in ("user", "assistant", "toolResult"):
                new_seq = self._session_manager.append_message(msg)
                seqs[i] = new_seq
                persisted += 1
        if persisted:
            info(f"[{self.channel_id}] 持久化了 {persisted} 条新消息到 session.jsonl")

    def _handle_event(self, event: dict, ctx) -> None:
        import asyncio
        etype = event.get("type", "")

        if etype == "tool_execution_start":
            label = (event.get("args") or {}).get("label", event.get("toolName", ""))
            info(f"  -> {event.get('toolName')}: {label}")
            # 不发送飞书消息，减少 API 调用

        elif etype == "tool_execution_end":
            result_str = _extract_tool_result(event.get("result"))
            status = "ERR" if event.get("isError") else "OK"
            info(f"  {status} {event.get('toolName')}")

            # 只在出错时通知用户
            if event.get("isError"):
                asyncio.ensure_future(ctx["respond"](f"_Error ({event.get('toolName')}): {_truncate(result_str, 200)}_"))

        elif etype == "compaction_start":
            info("上下文压缩开始")

        elif etype == "compaction_end":
            saved = event.get("tokensBefore", 0) - event.get("tokensAfter", 0)
            info(f"上下文压缩完成 (节省 {saved} tokens)")
            first_kept_seq = event.get("firstKeptSeq")
            summary = event.get("summary", "")
            tokens_before = event.get("tokensBefore", 0)
            if first_kept_seq is not None and summary and self._session_manager:
                self._session_manager.append_compaction(summary, first_kept_seq, tokens_before)
                info(f"  compaction entry 已写入 session (firstKeptSeq={first_kept_seq})")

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
