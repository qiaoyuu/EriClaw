"""
Events — 文件事件系统

监控 events/ 目录下的 JSON 事件文件，支持三种类型：
- immediate: 立即触发一次（用于脚本/webhook 发信号）
- one-shot: 在指定时间触发一次
- periodic: 按 cron 调度周期性触发
"""

import asyncio
import json
import os
import time
from pathlib import Path

from croniter import croniter

from src.log import info, warn


class EventsWatcher:
    def __init__(self, events_dir: str, slack: dict):
        self.events_dir = events_dir
        self.slack = slack
        self.timers: dict = {}
        self.crons: dict = {}
        self.start_time = time.time() * 1000
        self.known_files: set = set()
        self.stopped = True

    def start(self) -> None:
        self.stopped = False

        Path(self.events_dir).mkdir(parents=True, exist_ok=True)

        info(f"事件监控启动, 目录: {self.events_dir}")

        self.scan_existing()

        info(f"事件监控就绪, 跟踪 {len(self.known_files)} 个文件")

    def stop(self) -> None:
        self.stopped = True

        for timer in self.timers.values():
            timer.cancel()
        self.timers.clear()

        for cron_task in self.crons.values():
            cron_task.cancel()
        self.crons.clear()

        self.known_files.clear()
        info("事件监控已停止")

    def scan_existing(self) -> None:
        try:
            files = [f for f in os.listdir(self.events_dir) if f.endswith(".json")]
        except Exception:
            return

        for filename in files:
            self.handle_file(filename)

    def handle_file(self, filename: str) -> None:
        file_path = os.path.join(self.events_dir, filename)

        event = None
        try:
            content = Path(file_path).read_text("utf-8")
            event = self._parse_event(content, filename)
        except Exception as e:
            warn(f"解析事件文件失败: {filename}", str(e))
            self._delete_file(filename)
            return

        if not event:
            self._delete_file(filename)
            return

        self.known_files.add(filename)

        etype = event.get("type")
        if etype == "immediate":
            self._handle_immediate(filename, event)
        elif etype == "one-shot":
            self._handle_one_shot(filename, event)
        elif etype == "periodic":
            self._handle_periodic(filename, event)

    def _parse_event(self, content: str, filename: str) -> dict | None:
        data = json.loads(content)

        if not data.get("type") or not data.get("channelId") or not data.get("text"):
            raise ValueError(f"缺少必填字段 (type, channelId, text) in {filename}")

        etype = data["type"]
        if etype == "immediate":
            return {"type": "immediate", "channelId": data["channelId"], "text": data["text"]}
        elif etype == "one-shot":
            if not data.get("at"):
                raise ValueError(f"缺少 'at' 字段 for one-shot event in {filename}")
            return {"type": "one-shot", "channelId": data["channelId"], "text": data["text"], "at": data["at"]}
        elif etype == "periodic":
            if not data.get("schedule"):
                raise ValueError(f"缺少 'schedule' 字段 for periodic event in {filename}")
            return {
                "type": "periodic",
                "channelId": data["channelId"],
                "text": data["text"],
                "schedule": data["schedule"],
            }
        else:
            raise ValueError(f"未知事件类型 '{etype}' in {filename}")

    def _handle_immediate(self, filename: str, event: dict) -> None:
        file_path = os.path.join(self.events_dir, filename)
        try:
            mtime = os.path.getmtime(file_path) * 1000
            if mtime < self.start_time:
                info(f"过期的 immediate 事件, 删除: {filename}")
                self._delete_file(filename)
                return
        except Exception:
            return

        info(f"执行 immediate 事件: {filename}")
        self._execute(filename, event)

    def _handle_one_shot(self, filename: str, event: dict) -> None:
        at_time = event["at"]
        try:
            import datetime
            dt = datetime.datetime.fromisoformat(at_time)
            at_ms = dt.timestamp() * 1000
        except Exception:
            warn(f"无效的时间格式: {at_time} in {filename}")
            self._delete_file(filename)
            return

        now_ms = time.time() * 1000

        if at_ms <= now_ms:
            info(f"已过期的一次性事件, 删除: {filename}")
            self._delete_file(filename)
            return

        delay = (at_ms - now_ms) / 1000
        info(f"调度一次性事件: {filename} 在 {delay:.0f}s 后")

        async def _wait_and_execute():
            await asyncio.sleep(delay)
            if filename in self.timers:
                del self.timers[filename]
                info(f"执行一次性事件: {filename}")
                self._execute(filename, event)

        task = asyncio.ensure_future(_wait_and_execute())
        self.timers[filename] = task

    def _handle_periodic(self, filename: str, event: dict) -> None:
        schedule = event.get("schedule", "")
        try:
            croniter(schedule)
        except Exception as e:
            warn(f"无效的 cron 调度 {filename}: {schedule}", str(e))
            self._delete_file(filename)
            return

        async def _cron_loop():
            while not self.stopped:
                now = time.time()
                try:
                    cron = croniter(schedule, now)
                    next_time = cron.get_next(float)
                except Exception:
                    break

                delay = next_time - time.time()
                if delay < 0:
                    continue
                await asyncio.sleep(delay)
                if self.stopped:
                    break
                info(f"执行周期性事件: {filename}")
                self._execute(filename, event, delete_after=False)

        info(f"调度周期性事件: {filename}")
        task = asyncio.ensure_future(_cron_loop())
        self.crons[filename] = task

    def _execute(self, filename: str, event: dict, delete_after: bool = True) -> None:
        schedule_info = event.get("type", "unknown")
        if event["type"] == "one-shot":
            schedule_info = event.get("at", "unknown")
        elif event["type"] == "periodic":
            schedule_info = event.get("schedule", "unknown")

        message = f"[EVENT:{filename}:{event['type']}:{schedule_info}] {event['text']}"

        synthetic_event = {
            "type": "mention",
            "channel": event["channelId"],
            "user": "EVENT",
            "text": message,
            "ts": str(int(time.time() * 1000)),
        }

        enqueued = self.slack["enqueue_event"](synthetic_event)

        if enqueued and delete_after:
            self._delete_file(filename)
        elif not enqueued:
            warn(f"事件队列已满, 丢弃: {filename}")
            if delete_after:
                self._delete_file(filename)

    def _delete_file(self, filename: str) -> None:
        file_path = os.path.join(self.events_dir, filename)
        try:
            os.unlink(file_path)
        except FileNotFoundError:
            pass
        except Exception as e:
            warn(f"删除事件文件失败: {filename}", str(e))
        self.known_files.discard(filename)


def create_events_watcher(workspace_dir: str, slack: dict) -> EventsWatcher:
    events_dir = os.path.join(workspace_dir, "events")
    return EventsWatcher(events_dir, slack)
