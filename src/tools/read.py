"""
Read 工具 — 通过 Executor 读取文件
"""


DEFAULT_MAX_BYTES = 512 * 1024
DEFAULT_MAX_LINES = 5000


def _shell_escape(s: str) -> str:
    return "'" + s.replace("'", "'\\''") + "'"


def create_read_tool(executor):
    async def execute(tool_call_id, args, signal=None):
        path = args["path"]
        offset = args.get("offset")
        limit = args.get("limit")

        # 获取总行数
        count_result = await executor.exec(
            f"wc -l < {_shell_escape(path)}", {"signal": signal}
        )
        if count_result.code != 0:
            raise Exception(count_result.stderr or f"无法读取文件: {path}")
        total_file_lines = int(count_result.stdout.strip()) + 1

        start_line = max(1, offset) if offset else 1
        if start_line > total_file_lines:
            raise Exception(f"偏移 {offset} 超出文件末尾 (共 {total_file_lines} 行)")

        if start_line == 1:
            cmd = f"cat {_shell_escape(path)}"
        else:
            cmd = f"tail -n +{start_line} {_shell_escape(path)}"

        result = await executor.exec(cmd, {"signal": signal})
        if result.code != 0:
            raise Exception(result.stderr or f"无法读取文件: {path}")

        content = result.stdout
        user_limited_lines = None

        if limit is not None:
            lines = content.split("\n")
            content = "\n".join(lines[:limit])
            user_limited_lines = limit

        content_bytes = len(content.encode("utf-8"))
        truncated = False
        if content_bytes > DEFAULT_MAX_BYTES:
            content = content[:DEFAULT_MAX_BYTES]
            truncated = True
        content_lines = content.split("\n")
        if len(content_lines) > DEFAULT_MAX_LINES:
            content = "\n".join(content_lines[:DEFAULT_MAX_LINES])
            truncated = True

        output_text = content
        end_line = start_line + len(content_lines) - 1

        # cat -n 行号前缀，让 LLM 在被截断时知道读到哪一行
        if output_text.strip():
            raw_lines = output_text.split("\n")
            numbered = [f"{(start_line + i):>6}\t{line}" for i, line in enumerate(raw_lines)]
            output_text = "\n".join(numbered)
            end_line = start_line + len(raw_lines) - 1

        if truncated:
            output_text += f"\n\n[显示行 {start_line}-{end_line} / {total_file_lines}, 已截断. 使用 offset={end_line + 1} 继续]"
        elif user_limited_lines is not None:
            lines_from_start = start_line - 1 + user_limited_lines
            if lines_from_start < total_file_lines:
                remaining = total_file_lines - lines_from_start
                output_text += f"\n\n[还有 {remaining} 行. 使用 offset={start_line + user_limited_lines} 继续]"

        return {"content": [{"type": "text", "text": output_text or "(空文件)"}]}

    return {
        "name": "read",
        "label": "read",
        "description": (
            "Read the contents of a file. Supports text files. Output is truncated to 5000 lines or 512KB. "
            "Use offset/limit for large files. For images, use bash with appropriate commands."
        ),
        "prompt_snippet": "Read file contents with optional offset/limit pagination",
        "prompt_guidelines": [
            "Use offset/limit for large files to paginate",
            "Read is preferred over bash cat for readability and line numbers",
        ],
        "parameters": {
            "type": "object",
            "properties": {
                "label": {
                    "type": "string",
                    "description": "Brief description of what you're reading and why (shown to user)",
                },
                "path": {
                    "type": "string",
                    "description": "Path to the file to read (relative or absolute)",
                },
                "offset": {
                    "type": "number",
                    "description": "Line number to start reading from (1-indexed)",
                },
                "limit": {
                    "type": "number",
                    "description": "Maximum number of lines to read",
                },
            },
            "required": ["label", "path"],
        },
        "execute": execute,
    }
