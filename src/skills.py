"""
SkillManager — Skills 自扩展系统

参考 pi-mono 的设计理念：Agent 通过 bash 脚本扩展自身能力。
技能以目录形式存储在 skills/ 下，每个技能包含 SKILL.md（元数据）和 run.sh（入口脚本）。

目录结构:
  {workspace}/skills/{skill_name}/
    ├── SKILL.md    ← 技能描述、参数说明
    └── run.sh      ← 可执行入口脚本
"""

import os
import shlex
from pathlib import Path


class SkillManager:
    """技能管理器 — 扫描、列出、执行技能脚本"""

    def __init__(self, skills_dir: str, executor):
        self.skills_dir = Path(skills_dir)
        self.executor = executor
        self._cache: list[dict] | None = None

    def _parse_skill_md(self, text: str) -> dict:
        """解析 SKILL.md，提取元数据"""
        meta = {"description": "", "args": ""}
        for line in text.split("\n"):
            line_lower = line.lower()
            if line_lower.startswith("description:"):
                meta["description"] = line.split(":", 1)[1].strip()
            elif line_lower.startswith("args:"):
                meta["args"] = line.split(":", 1)[1].strip()
        return meta

    def _scan(self) -> list[dict]:
        """扫描 skills 目录，返回可用技能列表"""
        if not self.skills_dir.exists():
            return []

        skills = []
        for entry in sorted(self.skills_dir.iterdir()):
            if not entry.is_dir():
                continue

            skill_md = entry / "SKILL.md"
            run_script = entry / "run.sh"

            if not skill_md.exists() or not run_script.exists():
                continue

            meta = self._parse_skill_md(skill_md.read_text("utf-8"))
            skills.append({
                "name": entry.name,
                "path": str(entry),
                "description": meta["description"],
                "args": meta["args"],
            })
        return skills

    def list_skills(self) -> list[dict]:
        """返回可用技能列表（带缓存）"""
        if self._cache is None:
            self._cache = self._scan()
        return self._cache

    def invalidate_cache(self) -> None:
        """清除缓存（新建技能后调用）"""
        self._cache = None

    async def run_skill(self, name: str, args: str, signal: dict | None = None) -> str:
        """执行指定技能脚本"""
        skills = self.list_skills()
        skill = next((s for s in skills if s["name"] == name), None)
        if not skill:
            available = ", ".join(s["name"] for s in skills) or "（无）"
            return f"技能 '{name}' 未找到。可用技能: {available}"

        script = Path(skill["path"]) / "run.sh"
        # 用 shlex 安全转义路径和参数
        cmd = f"bash {shlex.quote(str(script))} {shlex.quote(args)}"
        result = await self.executor.exec(cmd, {"signal": signal or {}})

        if result.code == 0:
            return result.stdout.strip() or "(技能执行完成，无输出)"
        else:
            return f"技能执行失败 (code={result.code}):\n{result.stderr}"

    def create_skill(self, name: str, script_content: str, description: str = "", args_desc: str = "") -> str:
        """创建新技能（写入 run.sh + SKILL.md）"""
        skill_dir = self.skills_dir / name
        skill_dir.mkdir(parents=True, exist_ok=True)

        # 写入 run.sh
        run_script = skill_dir / "run.sh"
        run_script.write_text(script_content.strip() + "\n", encoding="utf-8")
        run_script.chmod(0o755)  # 可执行

        # 写入 SKILL.md
        skill_md = skill_dir / "SKILL.md"
        md_content = f"# {name}\nDescription: {description}\nArgs: {args_desc}\n"
        skill_md.write_text(md_content, encoding="utf-8")

        self.invalidate_cache()
        return str(skill_dir)
