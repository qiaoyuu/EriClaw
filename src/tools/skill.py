"""
run_skill 工具 — 允许 Agent 执行 skills/ 下的自扩展脚本
"""


def create_skill_tool(skill_manager):
    """创建 run_skill 工具。

    skill_manager 是 SkillManager 实例，提供 list_skills() 和 run_skill()。
    """

    async def execute(tool_call_id, args, signal=None):
        name = args.get("name", "")
        skill_args = args.get("args", "")

        output = await skill_manager.run_skill(name, skill_args, signal)
        return {"content": [{"type": "text", "text": output}]}

    return {
        "name": "run_skill",
        "label": "run_skill",
        "description": (
            "执行一个技能脚本。技能是预装在 skills/ 目录中的 bash 脚本，"
            "用于扩展 Agent 能力（如自动化部署、代码生成、数据迁移等）。"
            "先问用户想用哪个技能，不要自己猜。"
        ),
        "prompt_snippet": "Execute a skill script from the skills/ directory",
        "prompt_guidelines": [
            "Ask the user which skill to use - don't guess",
        ],
        "parameters": {
            "type": "object",
            "properties": {
                "label": {
                    "type": "string",
                    "description": "本次技能调用的简要说明（展示给用户）",
                },
                "name": {
                    "type": "string",
                    "description": "技能名称，对应 skills/{name}/ 目录",
                },
                "args": {
                    "type": "string",
                    "description": "传递给技能 run.sh 的参数",
                },
            },
            "required": ["label", "name"],
        },
        "execute": execute,
    }
