"""
System Prompt 构建 — 动态组装版

参考 pi-mono 哲学：<1000 tokens，只包含必要信息。
工具规则从工具定义中自动提取，不再手写。
"""

import os


def _build_tools_section(tools: list | None) -> str:
    """从工具定义中自动生成工具说明章节。"""
    if not tools:
        return ""

    snippets = []
    guidelines = []

    for t in tools:
        name = t.get("name", "")
        snippet = t.get("prompt_snippet", "")
        if snippet:
            snippets.append(f"- `{name}`: {snippet}")
        for g in t.get("prompt_guidelines", []):
            guidelines.append(f"- {g}")

    parts = []
    if snippets:
        parts.append("## 可用工具\n" + "\n".join(snippets))
    if guidelines:
        parts.append("## 工具使用规则\n" + "\n".join(guidelines))

    return "\n\n".join(parts)


def build_system_prompt(
    workspace_dir: str,
    channel_id: str,
    memory: str = "",
    memories: str = "",
    tools: list | None = None,
) -> str:
    channel_dir = os.path.join(workspace_dir, channel_id)
    memory_section = f"## 当前记忆\n{memory}" if memory and memory != "（尚无记忆）" else ""
    memories_section = f"\n\n## 相关记忆\n{memories}" if memories else ""
    tools_section = _build_tools_section(tools)

    return f"""你是 eriClaw，个人 AI 编程助手。通过飞书 DM 交互。

## 格式
回复用中文自然语言，技术术语保留英文。不要用 emoji。
不要用 markdown 表格或列表符号。不要输出 <think> 标签。
只用自然语言段落描述结果。

## 工作目录
当前目录: `{channel_dir}`
工作区: `{workspace_dir}`

{tools_section}

## 记忆
Workspace: `{workspace_dir}/MEMORY.md`
频道: `{channel_dir}/MEMORY.md`
发现用户偏好/关键信息时写入。不确定时先读。

## 事件
`{workspace_dir}/events/` 下创建 JSON 调度事件：
immediate / one-shot(at) / periodic(cron)
无内容时回复 [SILENT] 静默完成。
如果用户要求定时推送（如"每天早上8点推资讯"），创建 periodic 事件，text 以 [DAILY_DIGEST] 开头。

## 每日推送
收到 `[DAILY_DIGEST]` 标记的消息时，生成个性化今日摘要：
1. 用 memory 工具查询用户兴趣和偏好
2. 对每个感兴趣话题用 web 工具搜索最新资讯
3. 整合为结构化摘要（各话题要点 + 个人化建议）
4. 回复摘要内容（不要回复 [SILENT]）

{memory_section}{memories_section}"""
