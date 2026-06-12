"""
Attach 工具 — 上传文件到 Slack

允许 LLM 在回复中附加文件（图片、文档等）分享给用户。
"""

# 全局上传函数，由 AgentRunner 在 run() 时设置
_upload_fn = None


def set_upload_function(fn):
    global _upload_fn
    _upload_fn = fn


def create_attach_tool():
    async def execute(tool_call_id, args, signal=None):
        if _upload_fn is None:
            raise Exception("上传功能尚未配置")

        if signal and isinstance(signal, dict) and signal.get("abort"):
            raise Exception("操作已中止")

        path = args["path"]
        title = args.get("title")

        import os.path
        if not os.path.exists(path):
            raise Exception(f"文件不存在: {path}")

        await _upload_fn(path, title)

        return {
            "content": [{"type": "text", "text": f"已附加文件: {title or os.path.basename(path)}"}]
        }

    return {
        "name": "attach",
        "label": "attach",
        "description": (
            "Attach a file to your response. "
            "Use this to share files, images, or documents with the user. "
            "Only files from the workspace can be attached."
        ),
        "prompt_snippet": "Attach a file to your response",
        "prompt_guidelines": [],
        "parameters": {
            "type": "object",
            "properties": {
                "label": {
                    "type": "string",
                    "description": "Brief description of what you're sharing (shown to user)",
                },
                "path": {
                    "type": "string",
                    "description": "Path to the file to attach",
                },
                "title": {
                    "type": "string",
                    "description": "Title for the file (defaults to filename)",
                },
            },
            "required": ["label", "path"],
        },
        "execute": execute,
    }
