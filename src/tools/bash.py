"""
Bash 工具 — 通过 Executor 执行命令
"""


def create_bash_tool(executor):
    async def execute(tool_call_id, args, signal=None):
        command = args["command"]
        timeout = args.get("timeout")
        result = await executor.exec(command, {"timeout": timeout, "signal": signal})

        output = ""
        if result.stdout:
            output += result.stdout
        if result.stderr:
            if output:
                output += "\n"
            output += result.stderr

        max_bytes = 512 * 1024
        max_lines = 5000

        truncated = False
        if len(output) > max_bytes:
            output = output[-max_bytes:]
            truncated = True
        lines = output.split("\n")
        if len(lines) > max_lines:
            output = "\n".join(lines[-max_lines:])
            truncated = True

        output_text = output or "(no output)"
        trunc_msg = (
            f"\n\n[输出被截断, 显示最后 {max_lines} 行 / {max_bytes // 1024}KB]"
            if truncated else ""
        )

        if result.code != 0:
            raise Exception(
                f"{output_text}{trunc_msg}\n\n命令退出码: {result.code}".strip()
            )

        return {"content": [{"type": "text", "text": output_text + trunc_msg}]}

    return {
        "name": "bash",
        "label": "bash",
        "description": (
            "Execute a bash command in the current working directory. "
            "Returns stdout and stderr combined. Output is truncated to last ~5000 lines or 512KB. "
            "Use this as your primary tool for exploring code, running builds, git operations, etc."
        ),
        "prompt_snippet": "Execute bash commands in the working directory",
        "prompt_guidelines": [
            "Bash is primary for file operations and system tasks",
            "Use the label parameter to describe what the command does",
            "如果命令失败，换一种方式重试",
        ],
        "parameters": {
            "type": "object",
            "properties": {
                "label": {
                    "type": "string",
                    "description": "Brief description of what this command does (shown to user)",
                },
                "command": {
                    "type": "string",
                    "description": "Bash command to execute",
                },
                "timeout": {
                    "type": "number",
                    "description": "Timeout in seconds (optional, no default timeout)",
                },
            },
            "required": ["label", "command"],
        },
        "execute": execute,
    }
