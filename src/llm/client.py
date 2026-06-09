"""
LLM Client — Provider Registry 的转发层

注册内置 Provider 后透传 stream / complete。
"""

from src.llm.provider_registry import register_provider, stream, complete
from src.llm.providers.anthropic import anthropic_provider
from src.llm.providers.minimax import minimax_provider

register_provider(anthropic_provider)
register_provider(minimax_provider)

__all__ = ["stream", "complete"]
