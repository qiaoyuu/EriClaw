"""
Tools — 创建 eriClaw 的自定义工具集

所有工具都通过 Executor 执行，支持 host 和 Docker 两种模式。
"""

from src.tools.attach import create_attach_tool, set_upload_function
from src.tools.bash import create_bash_tool
from src.tools.read import create_read_tool
from src.tools.write import create_write_tool
from src.tools.edit import create_edit_tool
from src.tools.grep import create_grep_tool
from src.tools.glob_ import create_glob_tool
from src.tools.ls import create_ls_tool
from src.tools.history import create_history_tool
from src.tools.skill import create_skill_tool
from src.tools.memory_tool import create_memory_tool
from src.tools.news import create_news_tool


def create_eri_tools(executor):
    return [
        create_bash_tool(executor),
        create_read_tool(executor),
        create_write_tool(executor),
        create_edit_tool(executor),
        create_grep_tool(executor),
        create_glob_tool(executor),
        create_ls_tool(executor),
        create_attach_tool(),
        create_news_tool(),
    ]


__all__ = ["create_eri_tools", "set_upload_function", "create_history_tool",
           "create_skill_tool", "create_memory_tool", "create_news_tool"]
