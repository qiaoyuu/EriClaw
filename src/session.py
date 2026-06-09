"""
Session 管理

包含:
  1. SessionManager — 将消息持久化到 context.jsonl
  2. AuthStorage — API Key 持久化
  3. SettingsManager — 设置持久化
"""

import json
import os
from pathlib import Path


# ── SessionManager ──

class SessionManager:
    """简化版 SessionManager — 仅支持 append + load 的 JSONL 文件"""

    def __init__(self, channel_dir: str, create: bool = True):
        self.channel_dir = channel_dir
        self.file_path = os.path.join(channel_dir, "context.jsonl")
        self._entries: list[dict] = []

        Path(channel_dir).mkdir(parents=True, exist_ok=True)

        if create and not os.path.exists(self.file_path):
            Path(self.file_path).write_text("", encoding="utf-8")

        self._load()

    def _load(self) -> None:
        self._entries = []
        if not os.path.exists(self.file_path):
            return
        content = Path(self.file_path).read_text("utf-8")
        seen = set()  # 按消息文本内容去重（忽略 timestamp）
        for line in content.strip().split("\n"):
            if not line:
                continue
            try:
                entry = json.loads(line)
                # 去重：只按文本内容去重，忽略 timestamp 差异
                msg = entry.get("message", {})
                texts = []
                c = msg.get("content", "")
                if isinstance(c, str):
                    texts.append(c)
                elif isinstance(c, list):
                    for block in c:
                        if isinstance(block, dict) and block.get("type") == "text":
                            texts.append(block.get("text", ""))
                content_key = "||".join(texts)  # 多段文本用 || 拼接
                role_key = msg.get("role", "")
                key = f"{role_key}:{content_key}"
                if key in seen:
                    continue
                seen.add(key)
                self._entries.append(entry)
            except Exception:
                pass
        # 如果发现重复，重写文件（清理重复）
        if len(self._entries) < content.strip().count("\n") + 1:
            self._flush()

    def append_message(self, message: dict) -> None:
        entry = {
            "timestamp": message.get("timestamp", int(__import__("time").time() * 1000)),
            "message": message,
        }
        self._entries.append(entry)
        try:
            with open(self.file_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception as e:
            print(f"Failed to persist message: {e}")

    def _flush(self) -> None:
        """重写整个 context.jsonl（去重后调用）"""
        try:
            with open(self.file_path, "w", encoding="utf-8") as f:
                for entry in self._entries:
                    f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception as e:
            print(f"Failed to flush session: {e}")

    def save_messages(self, messages: list[dict]) -> None:
        """替换全部消息（用于持久化 agent 完整上下文到 context.jsonl）"""
        import time
        self._entries = [
            {"timestamp": m.get("timestamp", int(time.time() * 1000)), "message": m}
            for m in messages
        ]
        self._flush()

    def get_entries(self) -> list[dict]:
        return self._entries

    def get_messages(self) -> list[dict]:
        return [e["message"] for e in self._entries]

    def build_session_context(self) -> dict:
        return {"messages": self.get_messages()}

    @staticmethod
    def open(file_path: str, channel_dir: str) -> "SessionManager":
        mgr = SessionManager(channel_dir, create=False)
        if os.path.exists(file_path):
            mgr.file_path = file_path
            mgr._load()
        return mgr

    @staticmethod
    def create(channel_dir: str) -> "SessionManager":
        return SessionManager(channel_dir, create=True)


# ── AuthStorage ──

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


# ── SettingsManager ──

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
