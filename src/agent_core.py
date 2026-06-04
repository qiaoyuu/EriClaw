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


# ── Token 估算 ──

def estimate_tokens(messages: list) -> int:
    total = 0
    for m in messages:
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
            text = f"[上下文压缩摘要]\n{m.get('summary', '')}"
            if m.get("memory_update"):
                text += f"\n[已持久化记忆]\n{m['memory_update']}"
            result.append({
                "role": "user",
                "content": [{"type": "text", "text": text}],
                "timestamp": m.get("timestamp"),
            })
        elif role == "branchSummary":
            result.append({
                "role": "user",
                "content": [{"type": "text", "text": f"[分支摘要]\n{m.get('summary', '')}"}],
                "timestamp": m.get("timestamp"),
            })
    return result


# ── Agent ──

COMPACTION_THRESHOLD = 0.75
KEEP_TURNS = 3

# 工具结果截断
# 单个工具结果文本最大字符数（≈1000 tokens），防止大文件内容撑爆上下文
MAX_TOOL_RESULT_CHARS = 3000


class Agent:
    def __init__(self, options: dict | None = None):
        options = options or {}
        init = options.get("initialState", {})

        self.system_prompt: str = init.get("systemPrompt", "")
        self.model: dict = init.get("model", {"id": "", "provider": "anthropic", "baseUrl": ""})
        self.tools: list = list(init.get("tools", []))

        self._messages: list = list(init.get("messages", []))
        self._listeners: set = set()
        self._abort_controller: Any = None
        self.is_streaming: bool = False
        self.get_api_key = options.get("getApiKey")

    @property
    def messages(self) -> list:
        return self._messages

    @messages.setter
    def messages(self, msgs: list) -> None:
        self._messages = list(msgs)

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

            user_msg = {
                "role": "user",
                "content": [{"type": "text", "text": text}],
                "timestamp": int(time.time() * 1000),
            }
            self._messages.append(user_msg)
            await self._emit({"type": "message_start", "message": user_msg})
            await self._emit({"type": "message_end", "message": user_msg})

            await self._run_loop(signal)

            await self._emit({"type": "agent_end", "messages": list(self._messages)})
        finally:
            self.is_streaming = False
            self._abort_controller = None

    async def _run_loop(self, signal: dict) -> None:
        has_tool_calls = True
        iterations = 0
        MAX_ITERATIONS = 50

        while has_tool_calls and iterations < MAX_ITERATIONS:
            iterations += 1
            if signal.get("abort"):
                raise _AbortError()

            await self._compact_if_needed(signal)
            await self._emit({"type": "turn_start"})

            llm_messages = convert_to_llm(self._messages)
            context = {
                "systemPrompt": self.system_prompt,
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
                tool_results = await self._execute_tools_parallel(assistant_msg, tool_calls, signal)

                # 截断过大的工具结果，避免文件内容在上下文中堆积
                tool_results = self._truncate_tool_results(tool_results)

                self._messages.append(assistant_msg)
                await self._emit({"type": "message_end", "message": assistant_msg})

                for tr in tool_results:
                    self._messages.append(tr)
                    await self._emit({"type": "message_start", "message": tr})
                    await self._emit({"type": "message_end", "message": tr})

                await self._emit({"type": "turn_end", "message": assistant_msg, "toolResults": tool_results})
            else:
                self._messages.append(assistant_msg)
                await self._emit({"type": "message_end", "message": assistant_msg})
                await self._emit({"type": "turn_end", "message": assistant_msg, "toolResults": []})

    # ── 上下文压缩 ──

    def _should_compact(self) -> bool:
        context_window = self.model.get("contextWindow", 128000)
        threshold = int(context_window * COMPACTION_THRESHOLD)
        estimated = estimate_tokens(self._messages)
        return estimated > threshold

    def _select_messages_for_compaction(self) -> dict | None:
        if len(self._messages) < 10:
            return None

        keep_count = 0
        split_index = len(self._messages)

        for i in range(len(self._messages) - 1, -1, -1):
            msg = self._messages[i]
            if msg.get("role") == "assistant":
                has_tc = any(c.get("type") == "toolCall" for c in (msg.get("content") or []) if isinstance(msg.get("content"), list))
                if not has_tc:
                    keep_count += 1
                    if keep_count >= KEEP_TURNS:
                        split_index = i
                        break

        if split_index < 2:
            return None

        compact = self._messages[:split_index]
        keep = self._messages[split_index:]

        if len(compact) < 4:
            return None

        return {"keep": keep, "compact": compact}

    async def _generate_summary(self, compact_messages: list, signal: dict) -> dict:
        """返回 {"summary": str, "memory_update": str}"""
        summary_prompt = """请总结以上对话，输出 JSON 格式（不要用 markdown 代码块包裹）。

JSON 包含两个字段：
1. "summary": 对话摘要。保留用户目标、已做决定、代码变更、关键技术决策、当前项目状态。用中文简洁总结。
2. "memory_update": 值得长期记住的新信息（用户偏好、关键事实、工作约定等）。如果无新信息值得长期记忆，设为空字符串。注意排除已有记忆，避免重复。"""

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
                "summary": parsed.get("summary", raw),
                "memory_update": parsed.get("memory_update", ""),
            }
        except json.JSONDecodeError:
            return {"summary": raw, "memory_update": ""}

    async def _compact_if_needed(self, signal: dict) -> None:
        if not self._should_compact():
            return
        if signal.get("abort"):
            return

        selection = self._select_messages_for_compaction()
        if not selection:
            return

        await self._emit({"type": "compaction_start"})

        tokens_before = estimate_tokens(self._messages)

        result = await self._generate_summary(selection["compact"], signal)
        if signal.get("abort"):
            return

        summary = result.get("summary", "")
        memory_update = result.get("memory_update", "")

        summary_message = {
            "role": "compactionSummary",
            "summary": summary,
            "memory_update": memory_update,
            "tokensBefore": tokens_before,
            "timestamp": int(time.time() * 1000),
        }

        self._messages = [summary_message, *selection["keep"]]

        tokens_after = estimate_tokens(self._messages)
        print(f"[Agent] 上下文压缩完成: {tokens_before} -> {tokens_after} tokens (节省 {tokens_before - tokens_after})", file=__import__("sys").stderr)

        await self._emit({
            "type": "compaction_end",
            "tokensBefore": tokens_before,
            "tokensAfter": tokens_after,
            "summary": summary,
            "memory_update": memory_update,
        })

    # ── 工具结果截断 ──

    def _truncate_tool_results(self, tool_results: list) -> list:
        """截断过大的工具结果文本，防止文件内容撑爆上下文"""
        for tr in tool_results:
            content = tr.get("content", [])
            if isinstance(content, list):
                for c in content:
                    if c.get("type") == "text":
                        text = c.get("text", "")
                        if len(text) > MAX_TOOL_RESULT_CHARS:
                            c["text"] = text[:MAX_TOOL_RESULT_CHARS] + (
                                f"\n\n[工具结果过长已截断: 原 {len(text)} 字符，保留前 "
                                f"{MAX_TOOL_RESULT_CHARS} 字符。需要完整内容请使用 read 工具]"
                            )
        return tool_results

    # ── 流式 LLM 调用 ──

    async def _stream_response(self, context: dict, api_key: str | None, signal: dict) -> dict:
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
        except _AbortError:
            result = result or _make_aborted_msg()
        except Exception as e:
            result = _make_error_msg(str(e))

        return result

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
