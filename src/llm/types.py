"""
LLM Provider 类型定义
"""

from typing import Any, AsyncGenerator, Callable

LlmProvider = dict
"""
Provider 接口:
{
    "name": str,
    "api": str,
    "match": Callable[[dict], bool],
    "stream": Callable[[dict, dict, dict], AsyncGenerator[dict, None]],
    "complete": Callable[[dict, dict, dict], Any],
}
"""

AssistantMessage = dict
"""
{
    "role": "assistant",
    "content": list,
    "api": str,
    "provider": str,
    "model": str,
    "usage": dict,
    "stopReason": str,
    "timestamp": int,
}
"""
