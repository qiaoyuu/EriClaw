"""
MiniMax Native Provider — 通过 OpenAI-compatible API 直接调用 MiniMax

绕过 MiniMax 的 Anthropic 适配层（/anthropic），直接调原生 /v1/chat/completions
解决 Anthropic 适配层多轮工具调用时上下文丢失的问题（in=0 / 空响应）。
"""

import json
import os
import time
from typing import AsyncGenerator

import httpx


# ── 格式转换 ──

def _to_openai_messages(messages: list, system_prompt: str | None = None) -> list:
    """将 eriClaw 内部消息格式转为 OpenAI Chat 格式"""
    result = []
    if system_prompt:
        result.append({"role": "system", "content": system_prompt})

    for msg in messages:
        role = msg.get("role")
        content_raw = msg.get("content", [])

        if role == "user":
            text = _extract_text(content_raw)
            result.append({"role": "user", "content": text or ""})

        elif role == "assistant":
            content_parts = content_raw if isinstance(content_raw, list) else []
            text_content = ""
            tool_calls = []
            for c in content_parts:
                if c.get("type") == "text":
                    text_content += c.get("text", "")
                elif c.get("type") == "toolCall":
                    tool_calls.append({
                        "id": c.get("id", ""),
                        "type": "function",
                        "function": {
                            "name": c.get("name", ""),
                            "arguments": json.dumps(c.get("arguments", {}), ensure_ascii=False),
                        },
                    })
            entry = {"role": "assistant"}
            # OpenAI API 要求 presence of content，无文本时设空字符串
            entry["content"] = text_content or ""
            if tool_calls:
                entry["tool_calls"] = tool_calls
            result.append(entry)

        elif role == "toolResult":
            text = _extract_text(content_raw)
            result.append({
                "role": "tool",
                "tool_call_id": msg.get("toolCallId", ""),
                "content": text or "",
            })

    return result


def _extract_text(content) -> str:
    """从 content（str / list）中提取纯文本"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for c in content:
            if isinstance(c, dict) and c.get("type") == "text":
                parts.append(c.get("text", ""))
        return "\n".join(parts)
    return ""


def _to_openai_tools(tools: list | None) -> list | None:
    """将 eriClaw 工具定义转为 OpenAI 工具格式"""
    if not tools:
        return None
    result = []
    for t in tools:
        result.append({
            "type": "function",
            "function": {
                "name": t.get("name", ""),
                "description": t.get("description", ""),
                "parameters": t.get("parameters", {"type": "object", "properties": {}}),
            },
        })
    return result


# ── 工具调用缓冲区 ──

class _ToolCallBuffer:
    """累积流式 tool_calls delta"""

    def __init__(self):
        self._calls: dict[int, dict] = {}

    def ingest(self, delta_tool_calls: list) -> None:
        for tc in delta_tool_calls:
            idx = tc.get("index", 0)
            if idx not in self._calls:
                self._calls[idx] = {"id": "", "function": {"name": "", "arguments": ""}}
            existing = self._calls[idx]
            if tc.get("id"):
                existing["id"] = tc["id"]
            fn = tc.get("function", {})
            if fn.get("name"):
                existing["function"]["name"] += fn["name"]
            if fn.get("arguments"):
                existing["function"]["arguments"] += fn["arguments"]

    def to_internal(self) -> list[dict]:
        """转为 eriClaw 内部 toolCall 格式"""
        result = []
        for idx in sorted(self._calls):
            tc = self._calls[idx]
            args_raw = tc["function"]["arguments"]
            try:
                args = json.loads(args_raw) if args_raw.strip() else {}
            except json.JSONDecodeError:
                args = {"_partial": args_raw}
            result.append({
                "type": "toolCall",
                "id": tc["id"],
                "name": tc["function"]["name"],
                "arguments": args,
            })
        return result


# ── SSE 解析（OpenAI 格式）──

async def _parse_openai_sse(response: httpx.Response, signal=None):
    buffer = ""
    async for chunk in response.aiter_bytes():
        if signal and isinstance(signal, dict) and signal.get("abort"):
            raise _AbortError()
        buffer += chunk.decode("utf-8", errors="replace")
        while "\n" in buffer:
            line, buffer = buffer.split("\n", 1)
            line = line.strip()
            if line.startswith("data: "):
                data = line[6:].strip()
                if data == "[DONE]":
                    return
                try:
                    yield json.loads(data)
                except json.JSONDecodeError:
                    pass
    # remaining
    if buffer.startswith("data: "):
        data = buffer[6:].strip()
        if data and data != "[DONE]":
            try:
                yield json.loads(data)
            except json.JSONDecodeError:
                pass


# ── Usage / StopReason ──

def _empty_usage():
    return {
        "input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0,
        "totalTokens": 0,
        "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0},
    }


def _extract_usage(data: dict | None):
    if not data:
        return _empty_usage()
    usage = data.get("usage", {})
    # OpenAI format: prompt_tokens, completion_tokens, total_tokens
    return {
        "input": usage.get("prompt_tokens", 0) or usage.get("promptTokens", 0),
        "output": usage.get("completion_tokens", 0) or usage.get("completionTokens", 0),
        "cacheRead": usage.get("cache_read_input_tokens", 0),
        "cacheWrite": usage.get("cache_creation_input_tokens", 0),
        "totalTokens": (
            usage.get("prompt_tokens", 0) + usage.get("completion_tokens", 0)
            + usage.get("total_tokens", 0)
        ) or 0,
        "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0},
    }


def _map_stop_reason(reason: str | None) -> str:
    mapping = {
        "stop": "stop",
        "length": "length",
        "tool_calls": "toolUse",
        "content_filter": "error",
    }
    return mapping.get(reason or "", reason or "stop")


# ── Stream 函数 ──

async def _stream_fn(model: dict, context: dict, options: dict | None = None) -> AsyncGenerator[dict, None]:
    options = options or {}
    api_key = options.get("apiKey") or os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("MINIMAX_API_KEY")
    if not api_key:
        raise ValueError("MiniMax API Key 未设置 (ANTHROPIC_API_KEY / MINIMAX_API_KEY)")

    base_url = model.get("baseUrl") or os.environ.get("LLM_BASE_URL") or "https://api.minimaxi.com"
    model_id = model.get("id") or os.environ.get("LLM_MODEL_ID") or "MiniMax-M2.7"
    max_tokens = options.get("maxTokens", 8192)
    signal = options.get("signal")

    # 删掉尾部 /v1 等冗余路径，确保用 /v1/chat/completions
    base_url = base_url.rstrip("/")
    if base_url.endswith("/v1"):
        base_url = base_url[:-3]
    if base_url.endswith("/anthropic"):
        base_url = base_url[:-10]

    openai_messages = _to_openai_messages(context.get("messages", []), context.get("systemPrompt"))
    openai_tools = _to_openai_tools(context.get("tools"))

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }

    body = {
        "model": model_id,
        "max_tokens": max_tokens,
        "stream": True,
        "messages": openai_messages,
    }
    if openai_tools:
        body["tools"] = openai_tools

    ts = time.strftime("%H:%M:%S")
    print(f"[LLM {ts}] -> {model_id} ({len(openai_messages)} msgs, {len(openai_tools) if openai_tools else 0} tools)", file=__import__("sys").stderr)

    async with httpx.AsyncClient() as client:
        response = await client.post(
            f"{base_url}/v1/chat/completions",
            headers=headers,
            json=body,
            timeout=300,
        )

        if response.status_code != 200:
            error_text = response.text[:500]
            raise ValueError(f"MiniMax API {response.status_code}: {error_text}")

        assistant_msg = {
            "role": "assistant", "content": [], "api": "minimax-chat",
            "provider": model.get("provider", "minimax"), "model": model_id,
            "usage": _empty_usage(), "stopReason": "stop",
            "timestamp": int(time.time() * 1000),
        }
        yield {"type": "start", "partial": dict(assistant_msg)}

        text_buffer = ""
        tool_buffer = _ToolCallBuffer()
        finish_reason = "stop"
        usage_data = None

        async for chunk in _parse_openai_sse(response, signal):
            choices = chunk.get("choices", [])
            if not choices:
                # 可能在 delta 之前就有 usage
                if chunk.get("usage"):
                    usage_data = chunk["usage"]
                continue

            delta = choices[0].get("delta", {})
            finish_reason = choices[0].get("finish_reason") or finish_reason

            # Text delta
            if delta.get("content"):
                text_buffer += delta["content"]
                assistant_msg["content"] = [{"type": "text", "text": text_buffer}]
                yield {"type": "text_delta", "contentIndex": 0, "delta": delta["content"], "partial": dict(assistant_msg)}

            # Tool call delta
            if delta.get("tool_calls"):
                tool_buffer.ingest(delta["tool_calls"])
                # 更新 assistant_msg 中的 tool_call 块（用于 partial 展示）
                tool_calls_internal = tool_buffer.to_internal()
                content = []
                if text_buffer:
                    content.append({"type": "text", "text": text_buffer})
                content.extend(tool_calls_internal)
                assistant_msg["content"] = content
                yield {"type": "toolcall_delta", "contentIndex": 0, "delta": delta["tool_calls"], "partial": dict(assistant_msg)}

        # Done — 组装最终消息
        final_content = []
        if text_buffer:
            final_content.append({"type": "text", "text": text_buffer})
        tool_calls = tool_buffer.to_internal()
        if tool_calls:
            final_content.extend(tool_calls)

        assistant_msg["content"] = final_content
        assistant_msg["stopReason"] = _map_stop_reason(finish_reason)

        if usage_data:
            assistant_msg["usage"] = _extract_usage({"usage": usage_data})
        elif chunk and chunk.get("usage"):
            assistant_msg["usage"] = _extract_usage(chunk)

        in_tokens = assistant_msg["usage"]["input"]
        out_tokens = assistant_msg["usage"]["output"]
        print(f"[LLM {ts}] <- {model_id} (in={in_tokens} out={out_tokens})", file=__import__("sys").stderr)
        yield {"type": "done", "reason": assistant_msg["stopReason"], "message": dict(assistant_msg)}


# ── Complete 函数（非流式，用于压缩摘要）──

async def _complete_fn(model: dict, context: dict, options: dict | None = None) -> dict:
    options = options or {}
    api_key = options.get("apiKey") or os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("MINIMAX_API_KEY")
    if not api_key:
        raise ValueError("MiniMax API Key 未设置 (ANTHROPIC_API_KEY / MINIMAX_API_KEY)")

    base_url = model.get("baseUrl") or os.environ.get("LLM_BASE_URL") or "https://api.minimaxi.com"
    model_id = model.get("id") or os.environ.get("LLM_MODEL_ID") or "MiniMax-M2.7"
    max_tokens = options.get("maxTokens", 8192)
    signal = options.get("signal")

    base_url = base_url.rstrip("/")
    if base_url.endswith("/v1"):
        base_url = base_url[:-3]
    if base_url.endswith("/anthropic"):
        base_url = base_url[:-10]

    openai_messages = _to_openai_messages(context.get("messages", []), context.get("systemPrompt"))
    openai_tools = _to_openai_tools(context.get("tools"))

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }

    body = {
        "model": model_id,
        "max_tokens": max_tokens,
        "messages": openai_messages,
    }
    if openai_tools:
        body["tools"] = openai_tools

    ts = time.strftime("%H:%M:%S")
    print(f"[LLM {ts}] -> {model_id} (complete, {len(openai_messages)} msgs)", file=__import__("sys").stderr)

    async with httpx.AsyncClient() as client:
        response = await client.post(
            f"{base_url}/v1/chat/completions",
            headers=headers,
            json=body,
            timeout=300,
        )

        if response.status_code != 200:
            error_text = response.text[:500]
            raise ValueError(f"MiniMax API {response.status_code}: {error_text}")

        result = response.json()

        choice = result.get("choices", [{}])[0]
        message = choice.get("message", {})
        finish_reason = choice.get("finish_reason", "stop")

        assistant_msg = {
            "role": "assistant", "content": [], "api": "minimax-chat",
            "provider": model.get("provider", "minimax"), "model": result.get("model", model_id),
            "usage": _extract_usage(result),
            "stopReason": _map_stop_reason(finish_reason),
            "timestamp": int(time.time() * 1000),
        }

        content = []
        # Text
        text_content = message.get("content", "")
        if text_content:
            content.append({"type": "text", "text": text_content})
        # Tool calls
        for tc in message.get("tool_calls", []):
            args_raw = tc.get("function", {}).get("arguments", "{}")
            try:
                args = json.loads(args_raw)
            except json.JSONDecodeError:
                args = {}
            content.append({
                "type": "toolCall",
                "id": tc.get("id", ""),
                "name": tc.get("function", {}).get("name", ""),
                "arguments": args,
            })
        assistant_msg["content"] = content

        out_tokens = assistant_msg["usage"]["output"]
        print(f"[LLM {ts}] <- {model_id} (in={assistant_msg['usage']['input']} out={out_tokens})", file=__import__("sys").stderr)
        return assistant_msg


# ── Provider 定义 ──

minimax_provider = {
    "name": "minimax",
    "api": "minimax-chat",
    "match": lambda model: model.get("provider") == "minimax",
    "stream": _stream_fn,
    "complete": _complete_fn,
}


class _AbortError(Exception):
    pass
