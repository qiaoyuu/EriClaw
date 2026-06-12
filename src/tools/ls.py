"""
LS 工具 — 通过 Executor 列出目录内容
"""


def _shell_escape(s: str) -> str:
    return "'" + s.replace("'", "'\\''") + "'"


def create_ls_tool(executor):
    async def execute(tool_call_id, args, signal=None):
        target_path = args.get("path", ".")
        depth_raw = args.get("depth", 2)
        d = min(depth_raw, 4) if depth_raw is not None else 2

        if d <= 0:
            hidden_flag = "" if args.get("showHidden") else '--ignore=".*"'
            cmd = f"ls -lhFA {hidden_flag} {_shell_escape(target_path)} 2>/dev/null | tail -n +2"
        else:
            hidden_flag = "" if args.get("showHidden") else '-not -name ".*"'

            which_result = await executor.exec(
                "command -v tree 2>/dev/null && echo yes || echo no", {"signal": signal}
            )
            has_tree = which_result.stdout.strip() == "yes"

            if has_tree:
                hidden_opt = "-a" if args.get("showHidden") else ""
                cmd = (
                    f"tree {hidden_opt} -L {d} --dirsfirst "
                    f"-I 'node_modules|.git|.venv|__pycache__' "
                    f"{_shell_escape(target_path)} 2>/dev/null | head -100"
                )
            else:
                cmd = (
                    f"find {_shell_escape(target_path)} -maxdepth {d} {hidden_flag} "
                    f"-not -path '*/node_modules/*' -not -path '*/.git/*' "
                    f"2>/dev/null | sort | head -100"
                )

        result = await executor.exec(cmd, {"signal": signal})
        if result.code != 0:
            raise Exception(result.stderr or f"无法列出目录: {target_path}")

        output = result.stdout.strip()
        if not output:
            return {"content": [{"type": "text", "text": f"(空目录: {target_path})"}]}

        return {"content": [{"type": "text", "text": output}]}

    return {
        "name": "ls",
        "label": "ls",
        "description": (
            "List directory contents with details (file type, size, modification time). "
            "Shows a tree-like view of the directory structure. Use this to explore project structure before reading files."
        ),
        "prompt_snippet": "List directory contents (tree view, max depth 4)",
        "prompt_guidelines": [
            "Use ls to explore project structure before reading individual files",
        ],
        "parameters": {
            "type": "object",
            "properties": {
                "label": {
                    "type": "string",
                    "description": "Brief description of what you're listing (shown to user)",
                },
                "path": {
                    "type": "string",
                    "description": "Directory path to list (default: current working directory)",
                },
                "depth": {
                    "type": "number",
                    "description": "Maximum depth for recursive listing (0 = current dir only, default: 2, max: 4)",
                },
                "showHidden": {
                    "type": "boolean",
                    "description": "Show hidden files (dotfiles). Default: false",
                },
            },
            "required": ["label"],
        },
        "execute": execute,
    }
