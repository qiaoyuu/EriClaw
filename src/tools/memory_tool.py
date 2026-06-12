"""Memory tool — allows Agent to query and update personal memory."""

import logging

logger = logging.getLogger(__name__)


def create_memory_tool(memory_service) -> dict:
    """Create a tool for querying and storing memories.

    The memory_service is captured in the closure of the execute function.
    """

    async def _execute(tool_call_id: str, args: dict, signal: dict) -> dict:
        result = await memory_service.handle_tool(args)
        return {"content": [{"type": "text", "text": result}]}

    return {
        "name": "memory",
        "description": "查询或更新个人记忆。当你需要了解用户的偏好、习惯、重要信息时使用 query 查询。"
                       "当用户明确表达喜好或告知重要信息时使用 store 存储。",
        "prompt_snippet": "Query or update user memory (preferences, facts, interests)",
        "prompt_guidelines": [
            "Query memory when unsure about user preferences or past information",
            "Store when user explicitly expresses preferences or shares personal information",
        ],
        "input_schema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["query", "store"],
                    "description": "query=查询记忆, store=存储新记忆",
                },
                "content": {
                    "type": "string",
                    "description": "查询关键词（action=query时）或要存储的具体内容（action=store时）",
                },
                "type": {
                    "type": "string",
                    "enum": ["preference", "fact", "topic_interest"],
                    "description": "记忆类型（仅 action=store 时需要）。preference=偏好, fact=事实, topic_interest=感兴趣的话题",
                },
            },
            "required": ["action", "content"],
        },
        "execute": _execute,
    }
