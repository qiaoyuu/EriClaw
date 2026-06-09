"""
Anthropic Messages API Provider

实现统一的 Provider 接口，支持 Anthropic Messages API
（也兼容 MiniMax / 其它 Anthropic-compatible API）
"""

import json
import os
import time
from typing import AsyncGenerator

import httpx


# ── 协议转换 ──

def _to_anthropic_format(messages: list, system_prompt: str | None = None):
    api_messages = []
    system = system_prompt or None

    for msg in messages:
        role = msg.get("role")
        content = msg.get("content", [])

        if role == "user":
            mapped_content = []
            if isinstance(content, str):
                mapped_content.append({"type": "text", "text": content})
            elif isinstance(content, list):
                for c in content:
                    if c.get("type") == "text":
                        mapped_content.append({"type": "text", "text": c["text"]})
                    elif c.get("type") == "image":
                        mapped_content.append({
                            "type": "image",
                            "source": {"type": "base64", "media_type": c.get("mimeType"), "data": c.get("data")},
                        })
                    else:
                        mapped_content.append(c)
            api_messages.append({"role": "user", "content": mapped_content})

        elif role == "assistant":
            mapped_content = []
            for c in content if isinstance(content, list) else []:
                ctype = c.get("type")
                if ctype == "text":
                    mapped_content.append({"type": "text", "text": c.get("text", "")})
                elif ctype == "thinking":
                    mapped_content.append({"type": "thinking", "thinking": c.get("thinking", "")})
                elif ctype == "toolCall":
                    mapped_content.append({
                        "type": "tool_use",
                        "id": c.get("id", ""),
                        "name": c.get("name", ""),
                        "input": c.get("arguments", {}),
                    })
            api_messages.append({"role": "assistant", "content": mapped_content})

        elif role == "toolResult":
            mapped_content = []
            for c in content if isinstance(content, list) else []:
                if c.get("type") == "text":
                    mapped_content.append({"type": "text", "text": c.get("text", "")})
                else:
                    mapped_content.append(c)
            api_messages.append({
                "role": "user",
                "content": [{
                    "type": "tool_result",
                    "tool_use_id": msg.get("toolCallId", ""),
                    "content": mapped_content,
                    "is_error": msg.get("isError", False),
                }],
            })

    return system, api_messages


def _to_anthropic_tools(tools: list | None):
    if not tools:
        return None
    result = []
    for t in tools:
        result.append({
            "name": t.get("name", ""),
            "description": t.get("description", ""),
            "input_schema": t.get("parameters", {"type": "object", "properties": {}}),
        })
    return result


# ── SSE 解析 ──

async def _parse_sse(response: httpx.Response, signal=None):
    buffer = ""
    async for chunk in response.aiter_bytes():
        if signal and isinstance(signal, dict) and signal.get("abort"):
            raise _AbortError()
        buffer += chunk.decode("utf-8", errors="replace")
        while "\n" in buffer:
            line, buffer = buffer.split("\n", 1)
            if line.startswith("data: "):
                data = line[6:].strip()
                if data:
                    try:
                        yield json.loads(data)
                    except json.JSONDecodeError:
                        pass
    if buffer.startswith("data: "):
        data = buffer[6:].strip()
        if data:
            try:
                yield json.loads(data)
            except json.JSONDecodeError:
                pass


class _AbortError(Exception):
    pass


# ── Helpers ──

def _empty_usage():
    return {
        "input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0,
        "totalTokens": 0,
        "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0},
    }


def _extract_usage(usage: dict | None):
    if not usage:
        return _empty_usage()
    return {
        "input": usage.get("input_tokens", 0),
        "output": usage.get("output_tokens", 0),
        "cacheRead": usage.get("cache_read_input_tokens", 0),
        "cacheWrite": usage.get("cache_creation_input_tokens", 0),
        "totalTokens": (
            usage.get("input_tokens", 0)
            + usage.get("output_tokens", 0)
            + usage.get("cache_read_input_tokens", 0)
            + usage.get("cache_creation_input_tokens", 0)
        ),
        "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0},
    }


def _map_stop_reason(reason: str | None):
    mapping = {
        "end_turn": "stop",
        "max_tokens": "length",
        "tool_use": "toolUse",
        "stop_sequence": "stop",
    }
    return mapping.get(reason, reason or "stop")


# ── Stream 函数 ──

async def _stream_fn(model: dict, context: dict, options: dict | None = None) -> AsyncGenerator[dict, None]:
    options = options or {}
    api_key = options.get("apiKey") or os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise ValueError("ANTHROPIC_API_KEY 未设置")

    base_url = model.get("baseUrl") or os.environ.get("ANTHROPIC_BASE_URL") or "https://api.anthropic.com"
    model_id = model.get("id") or os.environ.get("ANTHROPIC_MODEL_ID") or "claude-sonnet-4-5"
    max_tokens = options.get("maxTokens", 8192)
    signal = options.get("signal")

    system, messages = _to_anthropic_format(context.get("messages", []), context.get("systemPrompt"))
    tools = _to_anthropic_tools(context.get("tools"))

    headers = {
        "Content-Type": "application/json",
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
    }

    body = {
        "model": model_id,
        "max_tokens": max_tokens,
        "stream": True,
        "messages": messages,
    }
    if system:
        body["system"] = system
    if tools:
        body["tools"] = tools

    # Reasoning / thinking（默认关闭，需 LLM_REASONING=true）
    if model.get("reasoning"):
        budget = min(max_tokens - 1, 4096)
        body["thinking"] = {"type": "enabled", "budget_tokens": budget}

    ts = time.strftime("%H:%M:%S")
    print(f"[LLM {ts}] -> {model_id} ({len(messages)} msgs, {len(tools) if tools else 0} tools)", file=__import__("sys").stderr)

    async with httpx.AsyncClient() as client:
        response = await client.post(
            f"{base_url}/v1/messages",
            headers=headers,
            json=body,
            timeout=300,
        )

        if response.status_code != 200:
            error_text = response.text[:500]
            raise ValueError(f"Anthropic API {response.status_code}: {error_text}")

        assistant_msg = None

        start_msg = {
            "role": "assistant", "content": [], "api": "anthropic-messages",
            "provider": model.get("provider", "anthropic"), "model": model_id,
            "usage": _empty_usage(), "stopReason": "stop", "timestamp": int(time.time() * 1000),
        }
        yield {"type": "start", "partial": start_msg}
        assistant_msg = start_msg

        async for event in _parse_sse(response, signal):
            etype = event.get("type")

            if etype == "message_start":
                m = event.get("message", {})
                assistant_msg = {
                    "role": "assistant", "content": [], "api": "anthropic-messages",
                    "provider": model.get("provider", "anthropic"), "model": m.get("model", model_id),
                    "usage": _extract_usage(m.get("usage")),
                    "stopReason": _map_stop_reason(m.get("stop_reason")),
                    "timestamp": int(time.time() * 1000),
                }
                yield {"type": "start", "partial": dict(assistant_msg)}

            elif etype == "content_block_start":
                block = event.get("content_block", {})
                btype = block.get("type")
                if btype == "text":
                    assistant_msg["content"].append({"type": "text", "text": block.get("text", "")})
                    yield {"type": "text_start", "contentIndex": len(assistant_msg["content"]) - 1, "partial": dict(assistant_msg)}
                elif btype == "tool_use":
                    assistant_msg["content"].append({
                        "type": "toolCall",
                        "id": block.get("id", ""),
                        "name": block.get("name", ""),
                        "arguments": block.get("input", {}),
                    })
                    yield {"type": "toolcall_start", "contentIndex": len(assistant_msg["content"]) - 1, "partial": dict(assistant_msg)}
                elif btype == "thinking":
                    assistant_msg["content"].append({"type": "thinking", "thinking": block.get("thinking", "")})
                    yield {"type": "thinking_start", "contentIndex": len(assistant_msg["content"]) - 1, "partial": dict(assistant_msg)}

            elif etype == "content_block_delta":
                delta = event.get("delta", {})
                idx = event.get("index", 0)
                dtype = delta.get("type")
                if dtype == "text_delta" and idx < len(assistant_msg["content"]):
                    block = assistant_msg["content"][idx]
                    if block.get("type") == "text":
                        block["text"] += delta.get("text", "")
                    yield {"type": "text_delta", "contentIndex": idx, "delta": delta.get("text", ""), "partial": dict(assistant_msg)}
                elif dtype == "input_json_delta" and idx < len(assistant_msg["content"]):
                    block = assistant_msg["content"][idx]
                    if block.get("type") == "toolCall":
                        block["arguments"] = delta.get("partial_json", "")
                    yield {"type": "toolcall_delta", "contentIndex": idx, "delta": delta.get("partial_json", ""), "partial": dict(assistant_msg)}
                elif dtype == "thinking_delta" and idx < len(assistant_msg["content"]):
                    block = assistant_msg["content"][idx]
                    if block.get("type") == "thinking":
                        block["thinking"] += delta.get("thinking", "")
                    yield {"type": "thinking_delta", "contentIndex": idx, "delta": delta.get("thinking", ""), "partial": dict(assistant_msg)}

            elif etype == "content_block_stop":
                idx = event.get("index", 0)
                if idx < len(assistant_msg["content"]):
                    block = assistant_msg["content"][idx]
                    if block.get("type") == "toolCall" and isinstance(block.get("arguments"), str):
                        try:
                            block["arguments"] = json.loads(block["arguments"])
                        except json.JSONDecodeError:
                            block["arguments"] = {}
                    yield {"type": "toolcall_end", "contentIndex": idx, "toolCall": block, "partial": dict(assistant_msg)}

            elif etype == "message_delta":
                if assistant_msg:
                    assistant_msg["stopReason"] = _map_stop_reason(event.get("delta", {}).get("stop_reason"))
                    if event.get("usage"):
                        u = _extract_usage(event["usage"])
                        assistant_msg["usage"]["output"] += u["output"]

            elif etype == "message_stop":
                if assistant_msg:
                    print(f"[LLM {ts}] <- {model_id} (in={assistant_msg['usage']['input']} out={assistant_msg['usage']['output']})", file=__import__("sys").stderr)
                    yield {"type": "done", "reason": assistant_msg.get("stopReason", "stop"), "message": dict(assistant_msg)}
                return

    if assistant_msg:
        print(f"[LLM {ts}] <- {model_id} (in={assistant_msg['usage']['input']} out={assistant_msg['usage']['output']})", file=__import__("sys").stderr)
        yield {"type": "done", "reason": assistant_msg.get("stopReason", "stop"), "message": dict(assistant_msg)}


# ── Complete 函数 ──

async def _complete_fn(model: dict, context: dict, options: dict | None = None) -> dict:
    options = options or {}
    api_key = options.get("apiKey") or os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise ValueError("ANTHROPIC_API_KEY 未设置")

    base_url = model.get("baseUrl") or os.environ.get("ANTHROPIC_BASE_URL") or "https://api.anthropic.com"
    model_id = model.get("id") or os.environ.get("ANTHROPIC_MODEL_ID") or "claude-sonnet-4-5"
    max_tokens = options.get("maxTokens", 8192)
    signal = options.get("signal")

    system, messages = _to_anthropic_format(context.get("messages", []), context.get("systemPrompt"))
    tools = _to_anthropic_tools(context.get("tools"))

    headers = {
        "Content-Type": "application/json",
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
    }

    body = {
        "model": model_id,
        "max_tokens": max_tokens,
        "messages": messages,
    }
    if system:
        body["system"] = system
    if tools:
        body["tools"] = tools

    # Reasoning / thinking（默认关闭，需 LLM_REASONING=true）
    if model.get("reasoning"):
        budget = min(max_tokens - 1, 4096)
        body["thinking"] = {"type": "enabled", "budget_tokens": budget}

    ts = time.strftime("%H:%M:%S")
    print(f"[LLM {ts}] -> {model_id} ({len(messages)} msgs, {len(tools) if tools else 0} tools)", file=__import__("sys").stderr)

    async with httpx.AsyncClient() as client:
        response = await client.post(
            f"{base_url}/v1/messages",
            headers=headers,
            json=body,
            timeout=300,
        )

        if response.status_code != 200:
            error_text = response.text[:500]
            raise ValueError(f"Anthropic API {response.status_code}: {error_text}")

        result = response.json()
        assistant_msg = {
            "role": "assistant", "content": [], "api": "anthropic-messages",
            "provider": model.get("provider", "anthropic"), "model": result.get("model", model_id),
            "usage": _extract_usage(result.get("usage")),
            "stopReason": _map_stop_reason(result.get("stop_reason")),
            "timestamp": int(time.time() * 1000),
        }

        for block in result.get("content", []):
            if block.get("type") == "text":
                assistant_msg["content"].append({"type": "text", "text": block.get("text", "")})
            elif block.get("type") == "tool_use":
                assistant_msg["content"].append({
                    "type": "toolCall",
                    "id": block.get("id", ""),
                    "name": block.get("name", ""),
                    "arguments": block.get("input", {}),
                })

        print(f"[LLM {ts}] <- {model_id} (in={assistant_msg['usage']['input']} out={assistant_msg['usage']['output']})", file=__import__("sys").stderr)
        return assistant_msg


# ── Provider 定义 ──

anthropic_provider = {
    "name": "anthropic",
    "api": "anthropic-messages",
    "match": lambda model: model.get("api") == "anthropic-messages" and model.get("provider") != "minimax",
    "stream": _stream_fn,
    "complete": _complete_fn,
}
