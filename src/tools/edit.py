"""
Edit 工具 — 通过 Executor 进行精确文本替换编辑
"""


def _shell_escape(s: str) -> str:
    return "'" + s.replace("'", "'\\''") + "'"


def create_edit_tool(executor):
    async def execute(tool_call_id, args, signal=None):
        path = args["path"]
        old_text = args["oldText"]
        new_text = args["newText"]

        # 读取文件
        read_result = await executor.exec(f"cat {_shell_escape(path)}", {"signal": signal})
        if read_result.code != 0:
            raise Exception(read_result.stderr or f"文件未找到: {path}")

        content = read_result.stdout

        if old_text not in content:
            raise Exception(
                f"在 {path} 中未找到匹配的文本。oldText 必须完全匹配（包括空白和换行符）。"
            )

        occurrences = content.count(old_text)
        if occurrences > 1:
            raise Exception(
                f"在 {path} 中找到 {occurrences} 处匹配。文本必须是唯一的。请提供更多上下文。"
            )

        idx = content.index(old_text)
        new_content = content[:idx] + new_text + content[idx + len(old_text):]

        if content == new_content:
            raise Exception("替换没有产生变更。可能是特殊字符问题。")

        # 写入文件
        write_result = await executor.exec(
            f"printf '%s' {_shell_escape(new_content)} > {_shell_escape(path)}",
            {"signal": signal},
        )
        if write_result.code != 0:
            raise Exception(write_result.stderr or f"无法写入文件: {path}")

        return {"content": [{"type": "text", "text": f"成功替换 {path} 中的文本 ({len(old_text)} 字符 -> {len(new_text)} 字符)"}]}

    return {
        "name": "edit",
        "label": "edit",
        "description": (
            "Edit a file by replacing exact text. The oldText must match exactly (including whitespace). "
            "Use this for precise, surgical edits."
        ),
        "prompt_snippet": "Edit files by exact text replacement",
        "prompt_guidelines": [
            "oldText must be unique in the file (not found multiple times)",
            "oldText must match exactly including whitespace and newlines",
        ],
        "parameters": {
            "type": "object",
            "properties": {
                "label": {
                    "type": "string",
                    "description": "Brief description of the edit you're making (shown to user)",
                },
                "path": {
                    "type": "string",
                    "description": "Path to the file to edit (relative or absolute)",
                },
                "oldText": {
                    "type": "string",
                    "description": "Exact text to find and replace (must match exactly including whitespace)",
                },
                "newText": {
                    "type": "string",
                    "description": "New text to replace the old text with",
                },
            },
            "required": ["label", "path", "oldText", "newText"],
        },
        "execute": execute,
    }
