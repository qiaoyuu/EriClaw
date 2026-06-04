"""
Provider Registry — 多 LLM Provider 注册与路由

统一入口：stream() / complete()
根据 model.api 自动匹配已注册的 Provider。
"""

from typing import AsyncGenerator


_providers: dict[str, dict] = {}


def register_provider(provider: dict) -> None:
    if not provider.get("name") or not provider.get("api"):
        raise ValueError("Provider 缺少 name 或 api 字段")
    if not callable(provider.get("match")):
        raise ValueError(f"Provider {provider['name']} 未实现 match()")
    if not callable(provider.get("stream")):
        raise ValueError(f"Provider {provider['name']} 未实现 stream()")
    if not callable(provider.get("complete")):
        raise ValueError(f"Provider {provider['name']} 未实现 complete()")
    _providers[provider["api"]] = provider


def resolve_provider(model: dict) -> dict:
    if not model or not model.get("api"):
        raise ValueError("无法解析 Provider: model.api 未设置")
    for p in _providers.values():
        if p["match"](model):
            return p
    raise ValueError(f"未找到匹配的 Provider (api={model.get('api')})")


async def stream(model: dict, context: dict, options: dict | None = None) -> AsyncGenerator[dict, None]:
    provider = resolve_provider(model)
    async for event in provider["stream"](model, context, options or {}):
        yield event


async def complete(model: dict, context: dict, options: dict | None = None) -> dict:
    provider = resolve_provider(model)
    return await provider["complete"](model, context, options or {})
