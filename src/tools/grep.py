"""
Grep 工具 — 通过 Executor 搜索文件内容
"""


def _shell_escape(s: str) -> str:
    return "'" + s.replace("'", "'\\''") + "'"


def create_grep_tool(executor):
    async def execute(tool_call_id, args, signal=None):
        pattern = args["pattern"]
        search_path = args.get("path", ".")
        glob_pattern = args.get("glob")
        max_res = args.get("maxResults", 50)
        files_only = args.get("includeFilenamesOnly", False)

        # 检查 rg 是否可用
        which_result = await executor.exec(
            "command -v rg 2>/dev/null && echo rg || echo grep", {"signal": signal}
        )
        use_ripgrep = which_result.stdout.strip() == "rg"

        if use_ripgrep:
            glob_flag = f" -g {_shell_escape(glob_pattern)}" if glob_pattern else ""
            files_flag = " -l" if files_only else " -n"
            cmd = f"rg{files_flag}{glob_flag} --no-heading {_shell_escape(pattern)} {_shell_escape(search_path)} | head -{max_res + 1}"
        else:
            glob_flag = f" --include={_shell_escape(glob_pattern)}" if glob_pattern else ""
            files_flag = " -l" if files_only else " -n"
            cmd = f"grep -r{files_flag}{glob_flag} {_shell_escape(pattern)} {_shell_escape(search_path)} 2>/dev/null | head -{max_res + 1}"

        result = await executor.exec(cmd, {"signal": signal})
        if result.code != 0 and result.stderr:
            if result.code == 1 and not result.stderr:
                return {"content": [{"type": "text", "text": "(无匹配结果)"}]}
            raise Exception(result.stderr)

        output = result.stdout.strip()
        if not output:
            return {"content": [{"type": "text", "text": "(无匹配结果)"}]}

        lines = output.split("\n")
        has_more = len(lines) > max_res
        if has_more:
            lines.pop()

        text = f"搜索 `{pattern}` 找到 {max_res if has_more else len(lines)} 个匹配:\n```\n" + "\n".join(lines) + "\n```"
        if has_more:
            text += f"\n*结果已截断，仅显示前 {max_res} 行*"

        return {"content": [{"type": "text", "text": text}]}

    return {
        "name": "grep",
        "label": "grep",
        "description": (
            "Search file contents using regex patterns. Uses ripgrep (rg) if available, "
            "otherwise falls back to grep -r. Results include file paths and matching lines with line numbers."
        ),
        "prompt_snippet": "Search file contents with regex patterns",
        "prompt_guidelines": [
            "Prefer grep over bash for content search (faster, respects .gitignore)",
        ],
        "parameters": {
            "type": "object",
            "properties": {
                "label": {
                    "type": "string",
                    "description": "Brief description of what you're searching for (shown to user)",
                },
                "pattern": {
                    "type": "string",
                    "description": "Regex pattern to search for",
                },
                "path": {
                    "type": "string",
                    "description": "Directory or file to search in (default: current working directory)",
                },
                "glob": {
                    "type": "string",
                    "description": "File glob pattern to filter (e.g. '*.js', '*.{ts,tsx}')",
                },
                "maxResults": {
                    "type": "number",
                    "description": "Maximum number of results to return (default: 50)",
                },
                "includeFilenamesOnly": {
                    "type": "boolean",
                    "description": "Only show matching file paths, not the matching lines",
                },
            },
            "required": ["label", "pattern"],
        },
        "execute": execute,
    }
