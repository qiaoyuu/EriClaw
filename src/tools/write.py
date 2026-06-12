"""
Write 工具 — 通过 Executor 写入文件

将内容 base64 编码后，通过一条 python -c 命令在 executor 中解码并写入。
单条命令避免 && 和 mkdir -p 在 Windows cmd.exe 下的兼容问题。
"""

import base64


def create_write_tool(executor):
    async def execute(tool_call_id, args, signal=None):
        path = args["path"]
        content = args["content"]

        # base64 编码，避免 shell 特殊字符问题
        encoded = base64.b64encode(content.encode("utf-8")).decode("ascii")
        # 路径转正斜杠，避免反斜杠在 python -c 中被当转义字符
        safe_path = path.replace("\\", "/")

        # 一条 python -c 命令完成创建目录 + 写文件
        # 外层双引号兼容 cmd.exe；内层单引号是 Python 字符串字面量
        py_code = (
            "import pathlib, base64; "
            f"pathlib.Path('{safe_path}').parent.mkdir(parents=True, exist_ok=True); "
            f"pathlib.Path('{safe_path}').write_bytes(base64.b64decode('{encoded}'))"
        )
        cmd = f'python -c "{py_code}"'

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
        "prompt_snippet": "Write content to a file (auto-creates parent directories)",
        "prompt_guidelines": [
            "After writing, must run ls to verify the file was created",
            "Do not assume the file was written successfully - always verify",
        ],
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
