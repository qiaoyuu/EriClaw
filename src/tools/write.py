"""
Write 工具 — 通过 Executor 写入文件
"""


def _shell_escape(s: str) -> str:
    return "'" + s.replace("'", "'\\''") + "'"


def create_write_tool(executor):
    async def execute(tool_call_id, args, signal=None):
        path = args["path"]
        content = args["content"]
        import os as os_module
        dir_part = os_module.path.dirname(path) if "/" in path else "."
        cmd = f"mkdir -p {_shell_escape(dir_part)} && printf '%s' {_shell_escape(content)} > {_shell_escape(path)}"

        result = await executor.exec(cmd, {"signal": signal})
        if result.code != 0:
            raise Exception(result.stderr or f"无法写入文件: {path}")

        return {"content": [{"type": "text", "text": f"成功写入 {len(content)} 字节到 {path}"}]}

    return {
        "name": "write",
        "label": "write",
        "description": (
            "Write content to a file. Creates the file if it doesn't exist, overwrites if it does. "
            "Automatically creates parent directories."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "label": {
                    "type": "string",
                    "description": "Brief description of what you're writing (shown to user)",
                },
                "path": {
                    "type": "string",
                    "description": "Path to the file to write (relative or absolute)",
                },
                "content": {
                    "type": "string",
                    "description": "Content to write to the file",
                },
            },
            "required": ["label", "path", "content"],
        },
        "execute": execute,
    }
