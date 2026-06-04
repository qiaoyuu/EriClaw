"""
ChannelStore — 附件下载 + log.jsonl 持久化 + 消息回溯辅助
"""

import json
import os
import time
from pathlib import Path

import httpx

from src.log import info, warn


class ChannelStore:
    def __init__(self, working_dir: str):
        self.working_dir = working_dir
        attachments_dir = Path(working_dir) / "attachments"
        attachments_dir.mkdir(parents=True, exist_ok=True)

        # 用户/频道缓存
        self._users: dict[str, dict] = {}
        self._channels: dict[str, dict] = {}

        # 消息去重 (channel:ts -> timestamp)
        self._recently_logged: dict[str, float] = {}

    # ── 用户/频道缓存 ──

    @property
    def users(self) -> dict[str, dict]:
        return self._users

    @users.setter
    def users(self, value: dict[str, dict]):
        self._users = value

    @property
    def channels(self) -> dict[str, dict]:
        return self._channels

    @channels.setter
    def channels(self, value: dict[str, dict]):
        self._channels = value

    def get_user_name(self, user_id: str) -> str | None:
        u = self._users.get(user_id)
        if u:
            return u.get("name") or u.get("displayName")
        return None

    def get_channel_name(self, channel_id: str) -> str | None:
        c = self._channels.get(channel_id)
        return c.get("name") if c else None

    # ── 附件 ──

    def generate_local_filename(self, original_name: str, timestamp: str) -> str:
        ts = int(float(timestamp) * 1000)
        sanitized = "".join(c if c.isalnum() or c in "._-" else "_" for c in original_name)
        return f"{ts}_{sanitized}"

    def process_attachments(self, channel_id: str, files: list[dict], timestamp: str) -> list[dict]:
        attachments = []
        for f in files or []:
            url = f.get("url_private_download") or f.get("url_private")
            if not url or not f.get("name"):
                continue
            filename = self.generate_local_filename(f["name"], timestamp)
            local_path = f"{channel_id}/attachments/{filename}"
            attachments.append({"original": f["name"], "local": local_path})
        return attachments

    async def download_attachment(self, file: dict, bot_token: str, channel_id: str, timestamp: str) -> dict | None:
        url = file.get("url_private_download") or file.get("url_private")
        if not url or not file.get("name"):
            return None

        filename = self.generate_local_filename(file["name"], timestamp)
        relative_path = f"{channel_id}/attachments/{filename}"
        full_path = Path(self.working_dir) / relative_path

        (Path(self.working_dir) / channel_id / "attachments").mkdir(parents=True, exist_ok=True)

        try:
            async with httpx.AsyncClient() as client:
                response = await client.get(url, headers={"Authorization": f"Bearer {bot_token}"})
                response.raise_for_status()
                full_path.write_bytes(response.content)
            info(f"已下载附件: {file['name']} -> {relative_path}")
            return {"original": file["name"], "local": relative_path}
        except Exception as e:
            warn(f"下载附件失败: {file['name']}", str(e))
            return None

    async def download_attachments(self, files: list[dict], bot_token: str, channel_id: str, timestamp: str) -> list[dict]:
        if not files:
            return []
        import asyncio
        results = await asyncio.gather(
            *(self.download_attachment(f, bot_token, channel_id, timestamp) for f in files),
            return_exceptions=True,
        )
        return [r for r in results if isinstance(r, dict)]

    def ensure_channel_dir(self, channel_id: str) -> str:
        d = Path(self.working_dir) / channel_id
        d.mkdir(parents=True, exist_ok=True)
        return str(d)

    # ── 同步日志（在事件处理器中同步写入，确保不丢失） ──

    def sync_log_message(self, channel_id: str, entry: dict) -> bool:
        """同步写入 log.jsonl，返回是否实际写入（False 表示重复消息）"""
        dedup_key = f"{channel_id}:{entry.get('ts', '')}"
        now = time.time()

        # 去重：相同 channel+ts 在 60s 内不重复写入
        if dedup_key in self._recently_logged:
            return False
        self._recently_logged[dedup_key] = now

        # 60s 后清理去重缓存
        # (惰性清理：只在写入时检查过期条目)
        self._clean_dedup(now)

        self.ensure_channel_dir(channel_id)
        log_file = Path(self.working_dir) / channel_id / "log.jsonl"
        try:
            with open(log_file, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            return True
        except Exception as e:
            warn(f"写入日志失败: {channel_id}", str(e))
            return False

    def _clean_dedup(self, now: float | None = None) -> None:
        if now is None:
            now = time.time()
        stale = [k for k, v in self._recently_logged.items() if now - v > 60]
        for k in stale:
            self._recently_logged.pop(k, None)

    # ── 异步日志（兼容旧接口） ──

    def log_message(self, channel_id: str, entry: dict) -> None:
        self.ensure_channel_dir(channel_id)
        log_file = Path(self.working_dir) / channel_id / "log.jsonl"
        with open(log_file, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def log_raw(self, channel_id: str, entry: dict) -> None:
        self.log_message(channel_id, entry)

    def read_logs(self, channel_id: str) -> list[dict]:
        log_file = Path(self.working_dir) / channel_id / "log.jsonl"
        if not log_file.exists():
            return []
        content = log_file.read_text("utf-8")
        result = []
        for line in content.strip().split("\n"):
            if not line:
                continue
            try:
                result.append(json.loads(line))
            except Exception:
                pass
        return result
