"""
Agent 核心

自研实现 — Agent 类 + agent-loop

核心流程：
  1. 转换消息为 LLM 格式 → 调用 LLM API
  2. 解析响应：包含 tool_use → 执行工具（并行）→ 回到 1
  3. 包含 text → 返回结果

功能：
  - 并行工具执行
  - 自动上下文压缩（compaction）
  - 事件系统用于 Slack UI 更新
"""

import json
import math
import time
from typing import Any

from src.llm.provider_registry import stream, complete
from src.safety import SensitiveMask


# ── Token 估算 ──

def estimate_tokens(messages: list) -> int:
    """Token 估算 — 优先使用 LLM 返回的实际 usage 数据，回退到 chars/3 启发式。"""
    total = 0
    for m in messages:
        # 优先使用 LLM 返回的实际 token 计数
        usage = m.get("usage")
        if usage and usage.get("totalTokens", 0) > 0:
            total += usage["totalTokens"]
            continue

        content = m.get("content", "")
        if isinstance(content, str):
            total += math.ceil(len(content) / 3)
        elif isinstance(content, list):
            for c in content:
                ctype = c.get("type", "")
                if ctype == "text":
                    total += math.ceil(len(c.get("text", "")) / 3)
                if ctype == "toolCall":
                    total += math.ceil(len(c.get("name", "")) / 3)
                    total += len(json.dumps(c.get("arguments", {}))) / 3
        total += 5
    return math.ceil(total)


def estimate_text_length(messages: list) -> int:
    total = 0
    for m in messages:
        content = m.get("content", "")
        if isinstance(content, str):
            total += len(content)
        elif isinstance(content, list):
            for c in content:
                if c.get("type") == "text" and c.get("text"):
                    total += len(c["text"])
                if c.get("type") == "toolCall":
                    total += len(json.dumps(c.get("arguments", {})))
    return total


# ── convert_to_llm ──

def convert_to_llm(messages: list) -> list:
    result = []
    for m in messages:
        role = m.get("role", "")
        if role in ("user", "assistant", "toolResult"):
            result.append(m)
        elif role == "custom":
            content = m.get("content", "")
            if isinstance(content, str):
                content = [{"type": "text", "text": content}]
            result.append({"role": "user", "content": content, "timestamp": m.get("timestamp")})
        elif role == "compactionSummary":
            # 已注入到 system prompt，不转化为用户消息
            continue
        elif role == "branchSummary":
            result.append({
                "role": "user",
                "content": [{"type": "text", "text": f"[分支摘要]\n{m.get('summary', '')}"}],
                "timestamp": m.get("timestamp"),
            })
    return result


# ── Agent ──

# pi-mono 风格：Token 触发压缩
RESERVE_TOKENS = 16384       # context window 预留余量
KEEP_RECENT_TOKENS = 20000   # 保留最近的 token 数
COMPACTION_COOLDOWN_TURNS = 20  # 压缩后至少间隔 N 条新用户消息才再次自动压缩
POST_RESTORE_SKIP_TURNS = 5     # Session 恢复后前 N 条用户消息跳过压缩，避免加载大量历史后频繁压缩

# 工具结果截断
# 单个工具结果文本最大字符数（≈1000 tokens），防止大文件内容撑爆上下文
MAX_TOOL_RESULT_CHARS = 3000
# read 工具单独放宽阈值（≈5000 tokens），避免文件被截断后 LLM 将就回答
MAX_READ_RESULT_CHARS = 15000


class Agent:
    def __init__(self, options: dict | None = None):
        options = options or {}
        init = options.get("initialState", {})

        self.system_prompt: str = init.get("systemPrompt", "")
        self.model: dict = init.get("model", {"id": "", "provider": "anthropic", "baseUrl": ""})
        self.tools: list = list(init.get("tools", []))

        self._messages: list = list(init.get("messages", []))
        # _message_seqs: 与 _messages 平行的 session seq 列表。
        # seq 来自 SessionManager.append_message() 的返回值，用于 compaction 时定位 firstKeptSeq。
        # None 表示消息尚未持久化到 session 文件。
        self._message_seqs: list[int | None] = [None] * len(self._messages)
        self._listeners: set = set()
        self._abort_controller: Any = None
        self.is_streaming: bool = False
        self.get_api_key = options.get("getApiKey")
        self.memory_manager = options.get("memoryManager")
        self.memory_service = options.get("memoryService")
        self.audit_log = options.get("auditLog")  # async callable(tool_name, tool_call_id, args, is_error)
        self._tool_only_rounds: int = 0  # 连续工具调用轮次计数
        self._user_turns: int = 0  # 累计用户消息数（用于压缩冷却）
        self._last_compaction_turn: int = 0  # 上次压缩时的用户消息数
        self._skip_compaction_until_turn: int = 0  # 此轮数前跳过压缩（session 恢复后的冷却期）

        # 从已加载消息初始化 turn 计数（防止 session 恢复后冷却期不准）
        for m in self._messages:
            if m.get("role") == "user":
                self._user_turns += 1
            elif m.get("role") == "compactionSummary":
                self._last_compaction_turn = self._user_turns

        # Session 恢复后的压缩冷却期：前 N 条用户消息不压缩
        if self._user_turns > 0:
            self._skip_compaction_until_turn = self._user_turns + POST_RESTORE_SKIP_TURNS

    @property
    def messages(self) -> list:
        return self._messages

    @messages.setter
    def messages(self, msgs: list) -> None:
        self._messages = list(msgs)
        self._message_seqs = [None] * len(msgs)
        # 重新计数 user_turns（可能从 session 加载了大量消息）
        self._user_turns = 0
        self._last_compaction_turn = 0
        for m in self._messages:
            if m.get("role") == "user":
                self._user_turns += 1
            elif m.get("role") == "compactionSummary":
                self._last_compaction_turn = self._user_turns
        # 消息集重新赋值后也进入压缩冷却期
        if self._user_turns > 0:
            self._skip_compaction_until_turn = self._user_turns + POST_RESTORE_SKIP_TURNS

    def load_messages_with_seqs(self, msgs: list[dict], seqs: list[int | None]) -> None:
        """从 session 加载消息及对应的 seq。"""
        self._messages = list(msgs)
        self._message_seqs = list(seqs)
        self._user_turns = 0
        self._last_compaction_turn = 0
        for m in self._messages:
            if m.get("role") == "user":
                self._user_turns += 1
            elif m.get("role") == "compactionSummary":
                self._last_compaction_turn = self._user_turns
        if self._user_turns > 0:
            self._skip_compaction_until_turn = self._user_turns + POST_RESTORE_SKIP_TURNS

    def subscribe(self, listener):
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)

    async def _emit(self, event: dict) -> None:
        for listener in list(self._listeners):
            try:
                if hasattr(listener, "__call__"):
                    result = listener(event)
                    if hasattr(result, "__await__"):
                        await result
            except Exception as e:
                print(f"[Agent] listener error: {e}")

    def abort(self) -> None:
        if self._abort_controller:
            self._abort_controller["abort"] = True

    async def prompt(self, text: str) -> None:
        if self.is_streaming:
            raise RuntimeError("Agent 正在运行中")

        self.is_streaming = True
        self._abort_controller = {"abort": False}
        signal = self._abort_controller

        try:
            await self._emit({"type": "agent_start"})

            self._user_turns += 1

            user_msg = {
                "role": "user",
                "content": [{"type": "text", "text": text}],
                "timestamp": int(time.time() * 1000),
            }
            self._messages.append(user_msg)
            await self._emit({"type": "message_start", "message": user_msg})
            await self._emit({"type": "message_end", "message": user_msg})

            # 只在用户消息开始时检查压缩，不在 tool loop 中间压缩
            await self._compact_if_needed(signal)

            await self._run_loop(signal)

            await self._emit({"type": "agent_end", "messages": list(self._messages)})
        finally:
            self.is_streaming = False
            self._abort_controller = None

    async def _run_loop(self, signal: dict) -> None:
        has_tool_calls = True
        iterations = 0
        MAX_ITERATIONS = 50

        # 从 MemoryService 检索相关记忆（仅在每轮对话开始时检索一次）
        retrieved_memories = ""
        if self.memory_service:
            try:
                last_user_text = self._get_last_user_text()
                if last_user_text:
                    results = await self.memory_service.retrieve(last_user_text, k=5)
                    if results:
                        lines = [f"- [{m.type}] {m.content}" for m in results]
                        retrieved_memories = "## 相关记忆\n" + "\n".join(lines)
            except Exception as e:
                print(f"[Agent] memory_service.retrieve failed: {e}")

        while has_tool_calls and iterations < MAX_ITERATIONS:
            iterations += 1
            if signal.get("abort"):
                raise _AbortError()

            await self._emit({"type": "turn_start"})

            # 将 compactionSummary 注入到 system prompt（不作为用户消息，避免 LLM 回复摘要本身）
            system = self.system_prompt
            summaries = [m for m in self._messages if m.get("role") == "compactionSummary"]
            if summaries:
                parts = []
                for s in summaries:
                    text = s.get("summary", "")
                    mem = s.get("memory_update", "")
                    if text.strip():
                        parts.append(text.strip())
                    if mem:
                        parts.append(f"[新记忆] {mem}")
                if parts:
                    system += "\n\n## 对话历史摘要（已压缩的早期对话）\n" + "\n\n".join(parts)

            # 注入 MemoryService 检索结果
            if retrieved_memories:
                system += "\n\n" + retrieved_memories

            llm_messages = convert_to_llm(self._messages)
            context = {
                "systemPrompt": system,
                "messages": llm_messages,
                "tools": self.tools,
            }

            api_key = None
            if self.get_api_key:
                api_key = await self.get_api_key(self.model.get("provider", ""))

            assistant_msg = await self._stream_response(context, api_key, signal)

            if signal.get("abort"):
                assistant_msg["stopReason"] = "aborted"
                assistant_msg["errorMessage"] = "已中止"
                self._messages.append(assistant_msg)
                await self._emit({"type": "message_end", "message": assistant_msg})
                break

            if assistant_msg.get("stopReason") in ("error", "aborted"):
                self._messages.append(assistant_msg)
                await self._emit({"type": "message_end", "message": assistant_msg})
                await self._emit({"type": "turn_end", "message": assistant_msg, "toolResults": []})
                break

            tool_calls = [c for c in assistant_msg.get("content", []) if c.get("type") == "toolCall"]
            has_tool_calls = len(tool_calls) > 0

            if has_tool_calls:
                self._tool_only_rounds += 1
                tool_results = await self._execute_tools_parallel(assistant_msg, tool_calls, signal)

                # 截断过大的工具结果，避免文件内容在上下文中堆积
                tool_results = self._truncate_tool_results(tool_results)

                # toolCall 占位块必须保留 — Anthropic API 要求 tool_result
                # 前必须有对应的 tool_use 块，移除后会导致 API 格式错误
                self._messages.append(assistant_msg)
                await self._emit({"type": "message_end", "message": assistant_msg})

                for tr in tool_results:
                    self._messages.append(tr)
                    await self._emit({"type": "message_start", "message": tr})
                    await self._emit({"type": "message_end", "message": tr})

                # 仅在连续 3+ 轮只有工具调用（无文本输出）时提示总结
                if self._tool_only_rounds >= 3:
                    summary_hint = {
                        "role": "user",
                        "content": [{"type": "text", "text": "工具已执行完毕，如果以上信息足够回答用户问题，请用中文总结回复，不要再调用工具。"}],
                        "timestamp": int(time.time() * 1000),
                    }
                    self._messages.append(summary_hint)
                    await self._emit({"type": "message_start", "message": summary_hint})
                    await self._emit({"type": "message_end", "message": summary_hint})

                await self._emit({"type": "turn_end", "message": assistant_msg, "toolResults": tool_results})
            else:
                self._tool_only_rounds = 0
                self._messages.append(assistant_msg)
                await self._emit({"type": "message_end", "message": assistant_msg})
                await self._emit({"type": "turn_end", "message": assistant_msg, "toolResults": []})

    # ── 工具方法 ──

    def _get_last_user_text(self) -> str:
        """提取 messages 中最后一条用户消息的文本内容。"""
        for m in reversed(self._messages):
            if m.get("role") == "user":
                content = m.get("content", "")
                if isinstance(content, list):
                    texts = [c.get("text", "") for c in content
                             if isinstance(c, dict) and c.get("type") == "text"]
                    return " ".join(texts)
                return str(content)
        return ""

    # ── 上下文压缩 ──

    def _should_compact(self) -> bool:
        context_window = self.model.get("contextWindow", 128000)
        estimated = estimate_tokens(self._messages)
        return estimated > context_window - RESERVE_TOKENS

    def _select_messages_for_compaction(self) -> dict | None:
        if len(self._messages) < 10:
            return None

        MIN_KEEP = 8  # 保底保留最近 8 条
        accumulated = 0

        # 从后向前遍历，累积 token 估算值
        cut_index = len(self._messages)
        for i in range(len(self._messages) - 1, -1, -1):
            accumulated += self._estimate_message_tokens(self._messages[i])
            if accumulated >= KEEP_RECENT_TOKENS:
                cut_index = i
                break

        # 所有消息的 token 总和仍不足 KEEP_RECENT_TOKENS，
        # 但 _should_compact 返回 True（消息数量多但每条很小）
        if cut_index >= len(self._messages):
            cut_index = max(0, len(self._messages) - MIN_KEEP)

        # 保底保留最近的 MIN_KEEP 条消息
        max_cut = len(self._messages) - MIN_KEEP
        if cut_index > max_cut:
            cut_index = max_cut

        if cut_index < 2:
            return None

        # 尝试对齐到用户消息边界（完整轮次）
        turn_boundary = self._find_turn_boundary(cut_index)
        if turn_boundary is not None and turn_boundary >= 2:
            cut_index = turn_boundary

        compact = self._messages[:cut_index]
        keep = self._messages[cut_index:]

        if len(compact) < 4:
            return None

        return {"keep": keep, "compact": compact, "split_index": cut_index}

    def _estimate_message_tokens(self, msg: dict) -> int:
        """估算单条消息的 token 数。"""
        content = msg.get("content", "")
        if isinstance(content, str):
            return max(1, math.ceil(len(content) / 3)) + 5
        elif isinstance(content, list):
            total = 0
            for c in content:
                ctype = c.get("type", "")
                if ctype == "text":
                    total += math.ceil(len(c.get("text", "")) / 3)
                elif ctype == "toolCall":
                    total += math.ceil(len(c.get("name", "")) / 3)
                    total += len(json.dumps(c.get("arguments", {}))) / 3
            return max(1, math.ceil(total)) + 5
        return 5

    def _find_turn_boundary(self, start_index: int) -> int | None:
        """从 start_index 向左查找最近的消息轮次起始位置（user 消息）。"""
        for i in range(start_index, -1, -1):
            if self._messages[i].get("role") == "user":
                return i
        return None

    async def _generate_summary(self, compact_messages: list, signal: dict) -> dict:
        """返回结构化摘要，参考 pi-mono 格式。

        Returns:
            dict with keys: goal, progress_done, progress_in_progress, progress_blocked,
                            key_decisions, next_steps, critical_context, memory_update
        """
        summary_prompt = """请总结以上对话，输出 JSON 格式（不要用 markdown 代码块包裹）。

JSON 包含以下字段：
1. "goal": 用户的核心目标或任务描述（一句话）
2. "progress_done": 已完成事项的列表（数组）
3. "progress_in_progress": 正在进行的事项列表（数组）
4. "progress_blocked": 受阻事项列表（数组）
5. "key_decisions": 关键技术决策或约定的列表（数组）
6. "next_steps": 下一步计划列表（数组）
7. "critical_context": 需要保留以便后续继续工作的关键上下文信息（如当前项目状态、文件路径、重要数据）
8. "memory_update": 值得长期记住的新信息（用户偏好、关键事实、工作约定等）。如果无新信息值得长期记忆，设为空字符串。注意排除已有记忆，避免重复。

请确保每个字段都是字符串或字符串数组，不要嵌套对象。"""

        llm_compatible = convert_to_llm(compact_messages)
        summary_messages = [
            {"role": "user", "content": [{"type": "text", "text": summary_prompt}], "timestamp": int(time.time() * 1000)},
            *llm_compatible,
        ]

        api_key = None
        if self.get_api_key:
            api_key = await self.get_api_key(self.model.get("provider", ""))

        try:
            result = await complete(
                self.model,
                {"messages": summary_messages},
                {"apiKey": api_key, "signal": signal, "maxTokens": 2048},
            )
            texts = [c.get("text", "") for c in result.get("content", []) if c.get("type") == "text"]
            raw = "\n".join(texts)
        except _AbortError:
            raise
        except Exception as e:
            print(f"[Agent] 压缩摘要生成失败: {e}")
            return {"summary": "(对话摘要生成失败)", "memory_update": ""}

        try:
            parsed = json.loads(raw)
            return {
                "goal": parsed.get("goal", ""),
                "progress_done": parsed.get("progress_done", []),
                "progress_in_progress": parsed.get("progress_in_progress", []),
                "progress_blocked": parsed.get("progress_blocked", []),
                "key_decisions": parsed.get("key_decisions", []),
                "next_steps": parsed.get("next_steps", []),
                "critical_context": parsed.get("critical_context", ""),
                "memory_update": parsed.get("memory_update", ""),
            }
        except json.JSONDecodeError:
            # Fallback: 用原始文本作为 goal，其余字段为空
            return {
                "goal": raw,
                "progress_done": [],
                "progress_in_progress": [],
                "progress_blocked": [],
                "key_decisions": [],
                "next_steps": [],
                "critical_context": "",
                "memory_update": "",
            }

    async def _compact_if_needed(self, signal: dict, trigger: str = "auto") -> None:
        """自动或手动触发上下文压缩。

        Args:
            trigger: "auto" — 自动检查阈值; "user" — 强制压缩
        """
        if signal.get("abort"):
            return

        # 冷却期：自动模式下，距上次压缩不足 N 条用户消息则跳过
        cooldown_remaining = (self._user_turns - self._last_compaction_turn) if trigger == "auto" else 999
        if trigger == "auto" and cooldown_remaining < COMPACTION_COOLDOWN_TURNS:
            return

        # Session 恢复冷却期：前 N 条用户消息不压缩（避免加载大量历史后频繁触发）
        grace_remaining = (self._skip_compaction_until_turn - self._user_turns) if trigger == "auto" else 999
        if trigger == "auto" and self._user_turns < self._skip_compaction_until_turn:
            return

        over_token = self._should_compact()
        force = trigger == "user"

        if not force and not over_token:
            return

        selection = self._select_messages_for_compaction()
        if not selection:
            return

        await self._emit({"type": "compaction_start"})

        tokens_before = estimate_tokens(self._messages)

        result = await self._generate_summary(selection["compact"], signal)
        if signal.get("abort"):
            return

        # 格式化结构化摘要
        goal = result.get("goal", "")
        progress_done = result.get("progress_done", [])
        progress_in_progress = result.get("progress_in_progress", [])
        progress_blocked = result.get("progress_blocked", [])
        key_decisions = result.get("key_decisions", [])
        next_steps = result.get("next_steps", [])
        critical_context = result.get("critical_context", "")
        memory_update = result.get("memory_update", "")

        # 组装格式化的摘要文本（用于持久化和注入）
        summary_parts = []
        if goal:
            summary_parts.append(f"目标: {goal}")
        if progress_done:
            summary_parts.append(f"已完成:\n" + "\n".join(f"- {item}" for item in progress_done))
        if progress_in_progress:
            summary_parts.append(f"进行中:\n" + "\n".join(f"- {item}" for item in progress_in_progress))
        if progress_blocked:
            summary_parts.append(f"受阻:\n" + "\n".join(f"- {item}" for item in progress_blocked))
        if key_decisions:
            summary_parts.append(f"关键决策:\n" + "\n".join(f"- {item}" for item in key_decisions))
        if next_steps:
            summary_parts.append(f"下一步:\n" + "\n".join(f"- {item}" for item in next_steps))
        if critical_context:
            summary_parts.append(f"关键上下文: {critical_context}")
        formatted_summary = "\n\n".join(summary_parts)

        # 持久化到 MemoryManager（兼容旧系统）
        if self.memory_manager:
            if formatted_summary:
                self.memory_manager.append_history(formatted_summary, {
                    "tokensBefore": tokens_before,
                    "trigger": trigger,
                })
            if memory_update:
                self.memory_manager.append_memory(memory_update)

        # 持久化到 MemoryService（混合检索系统）
        if self.memory_service and formatted_summary:
            try:
                await self.memory_service.store_conversation(formatted_summary, {
                    "tokensBefore": tokens_before,
                    "trigger": trigger,
                })
            except Exception as e:
                print(f"[Agent] memory_service.store_conversation failed: {e}")

        summary_message = {
            "role": "compactionSummary",
            "summary": formatted_summary,
            "memory_update": memory_update,
            "goal": goal,
            "progress_done": progress_done,
            "progress_in_progress": progress_in_progress,
            "progress_blocked": progress_blocked,
            "key_decisions": key_decisions,
            "next_steps": next_steps,
            "critical_context": critical_context,
            "tokensBefore": tokens_before,
            "timestamp": int(time.time() * 1000),
        }

        # 更新 _messages 和 _message_seqs（保持平行）
        split_index = selection["split_index"]
        kept_seqs = self._message_seqs[split_index:]  # 保留的 seq（可能有 None）
        self._messages = [summary_message, *selection["keep"]]
        self._message_seqs = [None, *kept_seqs]  # summary 的 seq 是 None

        # 获取第一个保留消息的 seq（用于 session compaction entry）
        first_kept_seq = kept_seqs[0] if kept_seqs else None

        tokens_after = estimate_tokens(self._messages)
        print(f"[Agent] 上下文压缩完成: {tokens_before} -> {tokens_after} tokens (节省 {tokens_before - tokens_after})", file=__import__("sys").stderr)

        await self._emit({
            "type": "compaction_end",
            "tokensBefore": tokens_before,
            "tokensAfter": tokens_after,
            "summary": formatted_summary,
            "memory_update": memory_update,
            "firstKeptSeq": first_kept_seq,
        })

        self._last_compaction_turn = self._user_turns

    # ── 工具结果截断 ──

    def _truncate_tool_results(self, tool_results: list) -> list:
        """截断过大的工具结果文本 + 敏感信息脱敏"""
        for tr in tool_results:
            tool_name = tr.get("toolName", "")
            # read 工具是 LLM 主动请求的内容，放宽阈值避免 LLM 将就回答
            max_chars = MAX_READ_RESULT_CHARS if tool_name == "read" else MAX_TOOL_RESULT_CHARS
            content = tr.get("content", [])
            if isinstance(content, list):
                for c in content:
                    if c.get("type") == "text":
                        text = c.get("text", "")
                        # 截断
                        if len(text) > max_chars:
                            c["text"] = text[:max_chars] + (
                                f"\n\n[工具结果过长已截断: 原 {len(text)} 字符，保留前 "
                                f"{max_chars} 字符。需要完整内容请使用 read 工具按需读取]"
                            )
                            text = c["text"]
                        # 脱敏（顺带执行，不额外遍历）
                        c["text"] = SensitiveMask.apply(text)
        return tool_results

    def _cleanup_tool_calls(self, assistant_msg: dict) -> None:
        """工具执行完成后，移除 assistant 消息中的 toolCall 占位块。

        toolCall 块在工具执行完成后不再需要，toolResult 已包含足够信息。
        移除后可节省 5K-10K tokens/长会话。
        """
        content = assistant_msg.get("content", [])
        if not isinstance(content, list):
            return
        filtered = [c for c in content if c.get("type") != "toolCall"]
        if len(filtered) != len(content):
            assistant_msg["content"] = filtered

    # ── 流式 LLM 调用 ──

    async def _stream_response(self, context: dict, api_key: str | None, signal: dict) -> dict:
        """流式 LLM 调用，带指数退避自动重试。"""
        import asyncio

        max_retries = 3
        base_delay = 1.0  # seconds

        for attempt in range(max_retries + 1):
            if signal.get("abort"):
                return _make_aborted_msg()

            result = None
            try:
                async for event in stream(self.model, context, {"apiKey": api_key, "signal": signal}):
                    etype = event.get("type", "")

                    if etype == "start":
                        result = event.get("partial")
                        await self._emit({"type": "message_start", "message": dict(result) if result else {}})

                    elif etype in ("text_delta", "text_start", "thinking_start", "thinking_delta"):
                        if result:
                            result = event.get("partial")
                            await self._emit({"type": "message_update", "message": dict(result) if result else {}})

                    elif etype in ("toolcall_start", "toolcall_delta"):
                        if result:
                            result = event.get("partial")

                    elif etype == "done":
                        result = event.get("message")

                    elif etype == "error":
                        result = event.get("error")

                if not result:
                    result = _make_error_msg("空响应")

                # 检查是否是临时错误（限流、超时等），决定是否重试
                if attempt < max_retries and _is_retryable(result):
                    delay = base_delay * (2 ** attempt)
                    print(f"[Agent] LLM 临时错误，{delay:.0f}s 后重试 ({attempt + 1}/{max_retries}): {result.get('errorMessage', '')}", file=__import__("sys").stderr)
                    await asyncio.sleep(delay)
                    continue

                return result

            except _AbortError:
                return result or _make_aborted_msg()
            except asyncio.TimeoutError:
                if attempt < max_retries:
                    delay = base_delay * (2 ** attempt)
                    print(f"[Agent] LLM 超时，{delay:.0f}s 后重试 ({attempt + 1}/{max_retries})", file=__import__("sys").stderr)
                    await asyncio.sleep(delay)
                    continue
                return _make_error_msg("LLM 请求超时")
            except Exception as e:
                if attempt < max_retries and _is_retryable_exception(e):
                    delay = base_delay * (2 ** attempt)
                    print(f"[Agent] LLM 错误，{delay:.0f}s 后重试 ({attempt + 1}/{max_retries}): {e}", file=__import__("sys").stderr)
                    await asyncio.sleep(delay)
                    continue
                return _make_error_msg(str(e))

        return result or _make_error_msg("重试耗尽")

    # ── 并行工具执行 ──

    async def _execute_tools_parallel(self, assistant_msg: dict, tool_calls: list, signal: dict) -> list:
        # 发出所有 tool_execution_start 事件
        for tc in tool_calls:
            if signal.get("abort"):
                break
            await self._emit({
                "type": "tool_execution_start",
                "toolCallId": tc.get("id"),
                "toolName": tc.get("name"),
                "args": tc.get("arguments"),
            })

        import asyncio

        async def _execute_one(tc: dict):
            if signal.get("abort"):
                return None

            tool = next((t for t in self.tools if t.get("name") == tc.get("name")), None)
            if not tool:
                error_result = _make_tool_result(tc.get("id", ""), tc.get("name", ""), f"工具 {tc.get('name')} 未找到", True)
                await self._emit({
                    "type": "tool_execution_end",
                    "toolCallId": tc.get("id"),
                    "toolName": tc.get("name"),
                    "result": error_result,
                    "isError": True,
                })
                return error_result

            try:
                tool_result = await tool["execute"](tc.get("id", ""), tc.get("arguments", {}), signal)
                content_data = tool_result.get("content", [{"type": "text", "text": "(完成)"}])
                result_msg = _make_tool_result(tc.get("id", ""), tc.get("name", ""), content_data, False)
                if self.audit_log:
                    await self.audit_log(tc.get("name", ""), tc.get("id", ""), tc.get("arguments", {}), False)
                await self._emit({
                    "type": "tool_execution_end",
                    "toolCallId": tc.get("id"),
                    "toolName": tc.get("name"),
                    "result": result_msg,
                    "isError": False,
                })
                return result_msg
            except _AbortError:
                return None
            except Exception as e:
                error_msg = _make_tool_result(tc.get("id", ""), tc.get("name", ""), f"错误: {e}", True)
                if self.audit_log:
                    await self.audit_log(tc.get("name", ""), tc.get("id", ""), tc.get("arguments", {}), True)
                await self._emit({
                    "type": "tool_execution_end",
                    "toolCallId": tc.get("id"),
                    "toolName": tc.get("name"),
                    "result": error_msg,
                    "isError": True,
                })
                return error_msg

        results = await asyncio.gather(*[_execute_one(tc) for tc in tool_calls], return_exceptions=True)
        return [r for r in results if r is not None and not isinstance(r, Exception)]


class _AbortError(Exception):
    pass


# ── 重试判断 ──

_RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
_RETRYABLE_ERROR_KEYWORDS = ["timeout", "rate limit", "too many requests",
                             "server error", "service unavailable", "gateway timeout",
                             "temporarily unavailable", "overloaded"]


def _is_retryable(result: dict) -> bool:
    """判断 LLM 响应是否可重试的临时错误。"""
    stop_reason = result.get("stopReason", "")
    if stop_reason != "error":
        return False
    error_msg = (result.get("errorMessage", "") or "").lower()
    # 检查 HTTP 状态码
    for code in _RETRYABLE_STATUS_CODES:
        if str(code) in error_msg:
            return True
    # 检查关键词
    for kw in _RETRYABLE_ERROR_KEYWORDS:
        if kw in error_msg:
            return True
    return False


def _is_retryable_exception(e: Exception) -> bool:
    """判断异常是否可重试。"""
    msg = str(e).lower()
    for kw in _RETRYABLE_ERROR_KEYWORDS:
        if kw in msg:
            return True
    # Connection errors
    if any(x in msg for x in ["connection", "reset", "refused", "broken", "name resolution"]):
        return True
    return False


# ── Helpers ──

def _make_tool_result(tool_call_id: str, tool_name: str, content, is_error: bool) -> dict:
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    return {
        "role": "toolResult",
        "toolCallId": tool_call_id,
        "toolName": tool_name,
        "content": content,
        "isError": is_error,
        "timestamp": int(time.time() * 1000),
    }


def _make_error_msg(text: str) -> dict:
    return {
        "role": "assistant",
        "content": [{"type": "text", "text": text}],
        "api": "anthropic-messages",
        "provider": "anthropic",
        "model": "",
        "usage": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "totalTokens": 0,
                  "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0}},
        "stopReason": "error",
        "errorMessage": text,
        "timestamp": int(time.time() * 1000),
    }


def _make_aborted_msg() -> dict:
    return {
        "role": "assistant",
        "content": [],
        "api": "anthropic-messages",
        "provider": "anthropic",
        "model": "",
        "usage": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "totalTokens": 0,
                  "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0}},
        "stopReason": "aborted",
        "errorMessage": "已中止",
        "timestamp": int(time.time() * 1000),
    }
