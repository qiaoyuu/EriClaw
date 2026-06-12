"""
Session 管理 — 纯 append-only JSONL 会话存储

参考 pi-mono 设计：
- 单个 session.jsonl 文件，append-only，永不覆盖
- 多种 entry 类型：session(header), message, compaction
- build_session_context() 处理压缩重建 LLM 消息列表

文件格式:
{"type":"session","version":1,"id":"...","timestamp":"...","cwd":"..."}
{"type":"message","seq":0,"timestamp":"...","message":{...role, content...}}
{"type":"message","seq":1,"timestamp":"...","message":{...}}
{"type":"compaction","timestamp":"...","summary":"...","firstKeptSeq":0,"tokensBefore":...}
{"type":"message","seq":2,"timestamp":"...","message":{...}}

AuthStorage 和 SettingsManager 保留不动。
"""

import json
import os
import time
from pathlib import Path


CURRENT_SESSION_VERSION = 1


# ── SessionManager ──

class SessionManager:
    """纯 append-only 会话存储，context.jsonl → session.jsonl"""

    def __init__(self, channel_dir: str):
        self.channel_dir = channel_dir
        self.file_path = os.path.join(channel_dir, "session.jsonl")
        self._entries: list[dict] = []  # 完整 entry 列表（含 header）
        self._msg_seq: int = 0          # 下一条消息的 seq
        self._modified = False

        Path(channel_dir).mkdir(parents=True, exist_ok=True)
        self._load_or_create()

    # ── 文件操作 ──

    def _load_or_create(self) -> None:
        if os.path.exists(self.file_path):
            self._load()
        else:
            self._create_new()

    def _create_new(self) -> None:
        import uuid
        header = {
            "type": "session",
            "version": CURRENT_SESSION_VERSION,
            "id": str(uuid.uuid4()),
            "timestamp": _now_iso(),
            "cwd": self.channel_dir,
        }
        self._entries = [header]
        self._msg_seq = 0
        self._write_all()
        self._modified = False

    def _load(self) -> None:
        content = Path(self.file_path).read_text("utf-8")
        self._entries = []
        self._msg_seq = 0
        for line in content.strip().split("\n"):
            if not line:
                continue
            try:
                entry = json.loads(line)
                self._entries.append(entry)
                if entry.get("type") == "message":
                    seq = entry.get("seq", -1)
                    if seq >= self._msg_seq:
                        self._msg_seq = seq + 1
            except Exception:
                pass
        # 确保有 header
        if not self._entries or self._entries[0].get("type") != "session":
            self._entries = []
            self._msg_seq = 0
            self._create_new()
        self._modified = False

    def _write_all(self) -> None:
        """全量重写（仅用于 header 初始化或修复，不用于常规操作）"""
        content = "\n".join(json.dumps(e, ensure_ascii=False) for e in self._entries) + "\n"
        Path(self.file_path).write_text(content, encoding="utf-8")

    def _append_entry(self, entry: dict) -> None:
        self._entries.append(entry)
        with open(self.file_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    # ── 写入接口 ──

    def append_message(self, message: dict) -> int:
        """追加一条消息。返回 seq（消息序号）。"""
        seq = self._msg_seq
        self._msg_seq += 1
        entry = {
            "type": "message",
            "seq": seq,
            "timestamp": _now_iso(),
            "message": message,
        }
        self._append_entry(entry)
        return seq

    def append_compaction(self, summary: str, first_kept_seq: int, tokens_before: int) -> None:
        """追加一条压缩记录。"""
        entry = {
            "type": "compaction",
            "timestamp": _now_iso(),
            "summary": summary,
            "firstKeptSeq": first_kept_seq,
            "tokensBefore": tokens_before,
        }
        self._append_entry(entry)

    # ── 读取接口 ──

    def build_session_context(self) -> list[dict]:
        """构建 LLM 消息列表，处理 compaction 重建。

        返回 agent 使用的消息列表（不含 seq）。
        如需同时获取 seq，使用 build_session_messages()。
        """
        messages, _ = self.build_session_messages()
        return messages

    def build_session_messages(self) -> tuple[list[dict], list[int | None]]:
        """构建 LLM 消息列表 + 对应的 seq 列表。

        Returns:
            (messages, seqs) — seqs 与 messages 一一对应。
            compactionSummary 的 seq 为 None。
        """
        # 找到最新 compaction
        compaction = None
        for entry in reversed(self._entries):
            if entry.get("type") == "compaction":
                compaction = entry
                break

        messages: list[dict] = []
        seqs: list[int | None] = []

        if compaction:
            first_seq = compaction["firstKeptSeq"]
            # 添加压缩摘要（seq = None）
            messages.append({
                "role": "compactionSummary",
                "summary": compaction.get("summary", ""),
                "tokensBefore": compaction.get("tokensBefore", 0),
                "timestamp": int(time.time() * 1000),
            })
            seqs.append(None)
            # 添加 seq >= first_seq 的消息
            for entry in self._entries:
                if entry.get("type") == "message" and entry.get("seq", -1) >= first_seq:
                    messages.append(entry["message"])
                    seqs.append(entry["seq"])
        else:
            for entry in self._entries:
                if entry.get("type") == "message":
                    messages.append(entry["message"])
                    seqs.append(entry.get("seq"))

        return messages, seqs

    def get_all_user_texts(self) -> set[str]:
        """获取所有用户消息文本（用于 log.jsonl 同步去重）"""
        texts: set[str] = set()
        for entry in self._entries:
            if entry.get("type") == "message":
                msg = entry.get("message", {})
                if msg.get("role") == "user":
                    content = msg.get("content", "")
                    if isinstance(content, list):
                        for c in content:
                            if isinstance(c, dict) and c.get("type") == "text":
                                texts.add(c.get("text", ""))
                    elif isinstance(content, str):
                        texts.add(content)
        return texts

    def get_message_count(self) -> int:
        return sum(1 for e in self._entries if e.get("type") == "message")

    def get_last_message_seq(self) -> int:
        """获取最后一条消息的 seq（用于判断哪些消息已持久化）"""
        for entry in reversed(self._entries):
            if entry.get("type") == "message":
                return entry.get("seq", -1)
        return -1

    def debug_entries(self) -> list[dict]:
        """返回所有 entry（用于调试）"""
        return list(self._entries)

    # ── 工厂方法 ──

    @staticmethod
    def open(channel_dir: str) -> "SessionManager":
        return SessionManager(channel_dir)

    @staticmethod
    def create(channel_dir: str) -> "SessionManager":
        return SessionManager(channel_dir)


# ── AuthStorage（不变） ──

class AuthStorage:
    """简化版 AuthStorage — 将 API Key 存储到 JSON 文件"""

    def __init__(self, auth_path: str | None = None):
        self.auth_path = auth_path
        self._data: dict[str, str] = {}
        self._load()

    def _load(self) -> None:
        if self.auth_path and os.path.exists(self.auth_path):
            try:
                self._data = json.loads(Path(self.auth_path).read_text("utf-8"))
            except Exception:
                self._data = {}

    def _save(self) -> None:
        if not self.auth_path:
            return
        p = Path(self.auth_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(self._data, indent=2), encoding="utf-8")

    async def get_api_key(self, provider: str) -> str | None:
        if provider == "anthropic":
            env_key = os.environ.get("ANTHROPIC_API_KEY")
            if env_key:
                return env_key
        credential = self._data.get(provider)
        if credential:
            if isinstance(credential, str):
                return credential
            if isinstance(credential, dict) and credential.get("key"):
                return credential["key"]
        return None

    def set_api_key(self, provider: str, key: str) -> None:
        self._data[provider] = key
        self._save()

    @staticmethod
    def create(auth_path: str) -> "AuthStorage":
        return AuthStorage(auth_path)


# ── SettingsManager（不变） ──

class SettingsManager:
    """简化版 SettingsManager — 设置持久化"""

    def __init__(self, settings_path: str):
        self.settings_path = settings_path
        self._data: dict = {}
        self._load()

    def _load(self) -> None:
        if os.path.exists(self.settings_path):
            try:
                self._data = json.loads(Path(self.settings_path).read_text("utf-8"))
            except Exception:
                self._data = {}

    def _save(self) -> None:
        p = Path(self.settings_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(self._data, indent=2), encoding="utf-8")

    def get(self, key: str, default=None):
        return self._data.get(key, default)

    def set(self, key: str, value) -> None:
        self._data[key] = value
        self._save()

    @staticmethod
    def from_storage(storage) -> "SettingsManager":
        mgr = SettingsManager(storage.settings_path)
        mgr._data = storage._data or {}
        return mgr


# ── 辅助 ──

def _now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()
