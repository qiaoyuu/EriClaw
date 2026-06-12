"""
History 搜索工具 — 允许 Agent 检索 HISTORY.md 中的历史对话摘要
"""


def create_history_tool(memory_manager):
    async def execute(tool_call_id, args, signal=None):
        keyword = args.get("keyword", "")
        max_results = min(args.get("maxResults", 3), 10)

        if not keyword:
            return {"content": [{"type": "text", "text": "请提供 keyword 参数"}]}

        results = memory_manager.search_history(keyword, max_results=max_results)

        if not results:
            return {"content": [{"type": "text", "text": f"未找到包含「{keyword}」的历史记录"}]}

        lines = [f"找到 {len(results)} 条相关历史记录：\n"]
        for r in results:
            ts = r.get("ts", "?")
            summary = r.get("summary", "")
            lines.append(f"--- {ts} ---\n{summary}\n")

        return {"content": [{"type": "text", "text": "\n".join(lines)}]}

    return {
        "name": "search_history",
        "label": "search_history",
        "description": (
            "搜索 HISTORY.md 中的历史对话摘要。"
            "当你需要回忆之前讨论过的内容、决定或配置时使用。"
            "支持中文和英文关键词搜索。"
        ),
        "prompt_snippet": "Search past conversation summaries for keywords",
        "prompt_guidelines": [
            "Use when you need to recall past discussions, decisions, or configurations",
        ],
        "parameters": {
            "type": "object",
            "properties": {
                "label": {
                    "type": "string",
                    "description": "本次搜索的简要说明（展示给用户）",
                },
                "keyword": {
                    "type": "string",
                    "description": "搜索关键词（中文或英文）",
                },
                "maxResults": {
                    "type": "number",
                    "description": "最大返回条数，默认 3，最大 10",
                },
            },
            "required": ["label", "keyword"],
        },
        "execute": execute,
    }
