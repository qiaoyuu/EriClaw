"""
Glob 工具 — 通过 Executor 按文件名模式搜索文件
"""


def _shell_escape(s: str) -> str:
    return "'" + s.replace("'", "'\\''") + "'"


def create_glob_tool(executor):
    async def execute(tool_call_id, args, signal=None):
        pattern = args["pattern"]
        search_path = args.get("path", ".")
        max_res = args.get("maxResults", 50)

        cmd = (
            f"find {_shell_escape(search_path)} -name {_shell_escape(pattern)} "
            f"-not -path '*/node_modules/*' -not -path '*/.git/*' "
            f"2>/dev/null | head -{max_res + 1}"
        )

        result = await executor.exec(cmd, {"signal": signal})
        if result.code != 0 and result.stderr:
            raise Exception(result.stderr)

        output = result.stdout.strip()
        if not output:
            return {"content": [{"type": "text", "text": f"路径 `{search_path}` 中未找到匹配 `{pattern}` 的文件"}]}

        lines = [l for l in output.split("\n") if l]
        has_more = len(lines) > max_res
        if has_more:
            lines.pop()

        text = f"搜索 `{pattern}` 找到 {max_res if has_more else len(lines)} 个文件:\n```\n" + "\n".join(lines) + "\n```"
        if has_more:
            text += f"\n*结果已截断，仅显示前 {max_res} 个*"

        return {"content": [{"type": "text", "text": text}]}

    return {
        "name": "glob",
        "label": "glob",
        "description": (
            "Find files by name pattern using glob matching. Uses the find command to locate files "
            "matching a pattern. Good for finding specific files when you know the name but not the location."
        ),
        "prompt_snippet": "Find files by name pattern (glob matching)",
        "prompt_guidelines": [
            "Prefer glob over bash find for file discovery (simpler, cleaner output)",
        ],
        "parameters": {
            "type": "object",
            "properties": {
                "label": {
                    "type": "string",
                    "description": "Brief description of what you're looking for (shown to user)",
                },
                "pattern": {
                    "type": "string",
                    "description": "File name pattern to search for (e.g. '*.js', '*.ts', '*test*', '**/README.md')",
                },
                "path": {
                    "type": "string",
                    "description": "Directory to search in (default: current working directory)",
                },
                "maxResults": {
                    "type": "number",
                    "description": "Maximum number of results to return (default: 50)",
                },
            },
            "required": ["label", "pattern"],
        },
        "execute": execute,
    }
