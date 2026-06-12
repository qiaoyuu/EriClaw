"""
MemoryManager — 两层记忆系统

参考 pi-mono/nanobot 的文件系统即数据库理念:
- MEMORY.md — 长期记忆（用户偏好、关键事实、工作约定），全量注入 system prompt
- HISTORY.md — 对话历史归档（压缩后的对话摘要），追加写入，按需检索

目录结构:
  data/{channelId}/
    ├── MEMORY.md       ← 长期记忆（覆盖式写入）
    ├── HISTORY.md      ← 对话归档（追加式 JSONL）
    ├── session.jsonl    ← 会话消息（append-only）
    └── log.jsonl        ← 原始消息日志
"""

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path


class MemoryManager:
    """
    两层记忆管理器。

    职责:
    - MEMORY.md: 读取/写入长期记忆
    - HISTORY.md: 追加压缩后的对话摘要、按关键词检索
    """

    def __init__(self, channel_dir: str):
        self.channel_dir = Path(channel_dir)
        self.channel_dir.mkdir(parents=True, exist_ok=True)
        self.memory_path = self.channel_dir / "MEMORY.md"
        self.history_path = self.channel_dir / "HISTORY.md"

    # ── MEMORY.md ──

    def read_memory(self) -> str:
        """读取长期记忆，无记忆时返回空字符串"""
        if self.memory_path.exists():
            content = self.memory_path.read_text("utf-8").strip()
            return content if content else ""
        return ""

    def update_memory(self, new_content: str) -> None:
        """覆盖写入 MEMORY.md。

        由 LLM 在压缩时负责合并新旧内容（通过 memory_update 字段），
        此处仅做持久化。
        """
        if not new_content:
            return
        self.memory_path.write_text(new_content.strip() + "\n", encoding="utf-8")

    def append_memory(self, addition: str) -> None:
        """追加内容到 MEMORY.md（用于增量更新）。"""
        if not addition:
            return
        existing = self.read_memory()
        combined = (existing + "\n\n" + addition).strip() if existing else addition.strip()
        self.memory_path.write_text(combined + "\n", encoding="utf-8")

    # ── HISTORY.md ──

    def append_history(self, summary: str, metadata: dict | None = None) -> None:
        """追加一条压缩后的对话摘要到 HISTORY.md。

        Args:
            summary: LLM 生成的对话摘要
            metadata: 可选的附加信息（如 tokensBefore, tokensAfter）
        """
        if not summary:
            return
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "summary": summary,
            **(metadata or {}),
        }
        with open(self.history_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def search_history(self, keyword: str, max_results: int = 3) -> list[dict]:
        """按关键词从 HISTORY.md 中检索历史摘要。

        Args:
            keyword: 搜索关键词
            max_results: 最大返回条数

        Returns:
            匹配的条目列表（按时间倒序，最新的在前）
        """
        if not self.history_path.exists() or not keyword:
            return []

        entries = []
        content = self.history_path.read_text("utf-8")
        kw_lower = keyword.lower()

        for line in content.strip().split("\n"):
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
                # 在 summary 和 metadata 中搜索关键字
                entry_str = json.dumps(entry, ensure_ascii=False).lower()
                if kw_lower in entry_str:
                    entries.append(entry)
            except json.JSONDecodeError:
                continue

        # 按时间倒序排列，取最近的结果
        entries.sort(key=lambda e: e.get("ts", ""), reverse=True)
        return entries[:max_results]

    def read_recent_history(self, limit: int = 5) -> list[dict]:
        """读取最近 N 条 HISTORY.md 条目。"""
        if not self.history_path.exists():
            return []

        lines = [l.strip() for l in self.history_path.read_text("utf-8").strip().split("\n") if l.strip()]
        results = []
        for line in lines[-limit:]:
            try:
                results.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return results
