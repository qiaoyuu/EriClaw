"""
eriClaw — AI Coding Agent with Slack IM integration (Socket Mode)

Usage:
  python -m eri [./data] [--sandbox host|docker:<container>]

Features:
  - Slack Socket Mode (WebSocket, no ngrok)
  - Per-channel message queue
  - Attachment auto-download
  - File event system (cron, webhook)
  - Channel message backfill on startup
  - Docker sandbox isolation
  - Log message sync to context
"""

import asyncio
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(override=True)

from src.agent import AgentManager, create_slack_context, sync_log_to_session_manager
from src.events import create_events_watcher
from src.log import info, success, warn, error as log_error, bot_response
from src.sandbox import parse_sandbox_arg, validate_sandbox
from src.store import ChannelStore

try:
    import aiohttp
    from slack_sdk.socket_mode.aiohttp import SocketModeClient
    from slack_sdk.socket_mode.response import SocketModeResponse
    from slack_sdk.web.async_client import AsyncWebClient
except ImportError:
    print("缺少 slack_sdk。安装: pip install slack-sdk slack-bolt")
    sys.exit(1)


# ── Config ──

def parse_args() -> tuple[Path, dict]:
    args = sys.argv[1:]
    working_dir = Path(os.getcwd()) / "data"
    sandbox_config: dict = {"type": "host"}

    i = 0
    while i < len(args):
        arg = args[i]
        if arg.startswith("--sandbox="):
            sandbox_config = parse_sandbox_arg(arg[len("--sandbox="):])
        elif arg == "--sandbox":
            i += 1
            sandbox_config = parse_sandbox_arg(args[i] if i < len(args) else "")
        elif not arg.startswith("-"):
            working_dir = Path(arg).resolve()
        i += 1

    return working_dir, sandbox_config


# ── Channel Queue ──

class ChannelQueue:
    def __init__(self) -> None:
        self._queue: list = []
        self._processing = False

    def enqueue(self, work):
        self._queue.append(work)
        asyncio.ensure_future(self._process_next())

    def size(self) -> int:
        return len(self._queue)

    async def _process_next(self):
        if self._processing or not self._queue:
            return
        self._processing = True
        work = self._queue.pop(0)
        try:
            await work()
        except Exception as e:
            log_error("队列处理错误", str(e))
        self._processing = False
        await self._process_next()


_channel_queues: dict[str, ChannelQueue] = {}


def get_queue(channel_id: str) -> ChannelQueue:
    if channel_id not in _channel_queues:
        _channel_queues[channel_id] = ChannelQueue()
    return _channel_queues[channel_id]


# ── Main ──

async def main():
    working_dir, sandbox_config = parse_args()
    port = int(os.environ.get("PORT", "3000"))

    slack_app_token = os.environ.get("SLACK_APP_TOKEN")
    slack_bot_token = os.environ.get("SLACK_BOT_TOKEN")

    if not slack_app_token:
        print("缺少 SLACK_APP_TOKEN (xapp-...)")
        sys.exit(1)
    if not slack_bot_token:
        print("缺少 SLACK_BOT_TOKEN (xoxb-...)")
        sys.exit(1)

    if not working_dir.exists():
        working_dir.mkdir(parents=True)

    # ── Slack 客户端 & Store ──

    # 自定义 aiohttp session，禁用 brotli 避免兼容问题
    _headers = {"Accept-Encoding": "gzip, deflate"}
    _aiohttp_session = aiohttp.ClientSession(headers=_headers)

    web_client = AsyncWebClient(token=slack_bot_token, session=_aiohttp_session)
    socket_client = SocketModeClient(app_token=slack_app_token, web_client=web_client)
    store = ChannelStore(str(working_dir))

    # ── 认证 ──

    auth = await web_client.auth_test()
    bot_user_id = auth["user_id"]
    bot_user_name = auth["user"]
    success(f"认证成功: {bot_user_name} ({bot_user_id})")

    # ── 获取用户 & 频道缓存 ──

    async def fetch_users() -> dict[str, dict]:
        users: dict[str, dict] = {}
        cursor = None
        while True:
            result = await web_client.users_list(limit=200, cursor=cursor)
            for m in (result.get("members") or []):
                uid = m.get("id")
                if uid and m.get("name") and not m.get("deleted"):
                    users[uid] = {
                        "id": uid,
                        "name": m["name"],
                        "displayName": m.get("real_name") or m["name"],
                    }
            cursor = (result.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                break
        return users

    async def fetch_channels() -> dict[str, dict]:
        channels: dict[str, dict] = {}
        # 公开/私有频道
        cursor = None
        while True:
            result = await web_client.conversations_list(
                types="public_channel,private_channel",
                exclude_archived=True,
                limit=200,
                cursor=cursor,
            )
            for c in (result.get("channels") or []):
                if c.get("id") and c.get("name") and c.get("is_member"):
                    channels[c["id"]] = {"id": c["id"], "name": c["name"]}
            cursor = (result.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                break
        # DM 频道
        cursor = None
        while True:
            result = await web_client.conversations_list(types="im", limit=200, cursor=cursor)
            for im in (result.get("channels") or []):
                if im.get("id"):
                    uid = im.get("user", "")
                    u = store._users.get(uid, {})
                    name = f"DM:{u.get('name', uid)}" if u else f"DM:{uid}"
                    channels[im["id"]] = {"id": im["id"], "name": name}
            cursor = (result.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                break
        return channels

    users_map = await fetch_users()
    channels_map = await fetch_channels()
    store._users = users_map
    store._channels = channels_map
    info(f"加载了 {len(channels_map)} 个频道, {len(users_map)} 个用户")

    # ── Agent Manager ──

    agent_manager = AgentManager(str(working_dir), sandbox_config)
    await agent_manager.init()

    # ── 启动时间戳（防止重连重放） ──
    startup_ts: str | None = None

    # ── 事件处理 ──

    async def process_event(event: dict, user_name: str = ""):
        e_type = event.get("type", "")
        channel = event.get("channel", "")
        user = event.get("user", "")
        text = event.get("text", "")
        ts = event.get("ts", "")
        channel_type = event.get("channel_type", "")
        files = event.get("files") or []

        if user == bot_user_id:
            return

        is_dm = channel_type == "im" or (channel and channel.startswith("D"))
        is_mention = e_type == "app_mention"

        if not is_dm and not is_mention:
            return

        import re
        clean_text = re.sub(r"<@[A-Z0-9]+>", "", text or "").strip()
        ctx_name = f"DM:{user}" if is_dm else channel

        info(f"[{ctx_name}] {clean_text[:100] or '(file share)'}")

        # Stop 命令
        if clean_text.lower() == "stop":
            if agent_manager.is_running(channel):
                agent_manager.abort(channel)
                await web_client.chat_postMessage(channel=channel, text="_已停止_")
            else:
                await web_client.chat_postMessage(channel=channel, text="_没有正在运行的任务_")
            return

        # /new 命令：清空上下文，开始新会话（同时清空 context.jsonl）
        if clean_text.lower() in ("/new", "/reset", "/clear"):
            if agent_manager.is_running(channel):
                await web_client.chat_postMessage(channel=channel, text="_正在运行中，请先 stop_")
                return
            runner = agent_manager.get_channel(channel)
            runner.clear_session()
            await web_client.chat_postMessage(
                channel=channel,
                text="_上下文已清理，开始新会话_"
            )
            return

        # 下载附件
        attachments = []
        if files:
            attachments = await store.download_attachments(files, slack_bot_token, channel, ts)

        # 创建 SlackContext
        ctx = create_slack_context(channel, web_client)

        try:
            await ctx["respond"]("_Thinking..._")

            from datetime import datetime, timezone
            now = datetime.now(timezone.utc).isoformat()

            formatted_message = f"[{now}] [{user_name or user}]: {clean_text}"

            if attachments:
                attachment_lines = [f"{working_dir}/{a['local']}" for a in attachments]
                formatted_message += "\n\n<attachments>\n" + "\n".join(attachment_lines) + "\n</attachments>"

            # 运行 agent
            runner = agent_manager.get_channel(channel)
            response = await runner.run(formatted_message, ctx, ts, user=user)

            await ctx["flush"]()

            # [SILENT] 处理
            if response and (response.strip() == "[SILENT]" or response.strip().startswith("[SILENT]")):
                await ctx["delete_message"]()
                info("静默响应（已删除消息）")
                return

            if response and response.strip():
                await ctx["set_working"](False)
                await ctx["replace_message"](response)
                bot_response(ctx_name, response)
            else:
                await ctx["replace_message"]("_完成_")
        except Exception as e:
            log_error("处理错误", str(e))
            try:
                await ctx["replace_message"](f"_错误: {e}_")
            except Exception:
                pass

    # ── Slack 事件处理 ──

    # WebSocket 生命周期回调
    socket_client.on_message_listeners.append(
        lambda msg: info(f"Slack WS 消息: {msg.type}") or True
    )
    socket_client.on_error_listeners.append(
        lambda msg: warn("Slack WS 错误")
    )
    socket_client.on_close_listeners.append(
        lambda msg: info("Slack 连接关闭")
    )

    # Socket Mode 请求处理
    async def handle_socket_request(client: SocketModeClient, req):
        # 解析 payload
        payload = req.payload if isinstance(req.payload, dict) else {}
        event = payload.get("event", payload)
        event_type = event.get("type", payload.get("type", ""))

        # 先回复 ack
        await client.send_socket_mode_response(
            SocketModeResponse(envelope_id=req.envelope_id)
        )

        # 连接事件（只在首次 connected 时日志输出）
        if req.type == "connected":
            success("Slack Socket Mode 已连接")
            return

        # app_mention: @eriClaw 在频道中被 @
        if event_type == "app_mention":
            e = event
            if e.get("channel", "").startswith("D"):
                return
            if e.get("user") == bot_user_id:
                return

            # 同步落盘
            user_name = store.get_user_name(e.get("user", ""))
            _log_user_message(e, store, user_name)

            ch = e.get("channel", "")
            # startupTs 检查（仅记录不处理）
            if startup_ts and e.get("ts", "0") < startup_ts:
                info(f"[{ch}] 跳过启动前消息（仅落盘）: {(e.get('text', '')[:30])}")
                return

            if agent_manager.is_running(ch):
                await web_client.chat_postMessage(
                    channel=ch, text="_正在工作中，请稍候。输入 `@eriClaw stop` 取消。_"
                )
                return

            get_queue(ch).enqueue(lambda: process_event(e, user_name or ""))
            return

        # message: DM + 频道消息
        if event_type == "message":
            e = event
            if e.get("bot_id") or not e.get("user") or e.get("user") == bot_user_id:
                return
            if e.get("subtype") is not None and e.get("subtype") != "file_share":
                return
            if not e.get("text") and (not e.get("files") or len(e.get("files", [])) == 0):
                return

            is_dm = e.get("channel_type") == "im" or e.get("channel", "").startswith("D")
            is_bot_mention = e.get("text", "") and f"<@{bot_user_id}>" in e.get("text", "")

            # 跳过频道的 @mention（由 app_mention 处理）
            if not is_dm and is_bot_mention:
                return

            # 同步落盘（所有消息都记录）
            user_name = store.get_user_name(e.get("user", ""))
            _log_user_message(e, store, user_name)

            if not is_dm:
                return

            ch = e.get("channel", "")
            # startupTs 检查
            if startup_ts and e.get("ts", "0") < startup_ts:
                info(f"[{ch}] 跳过启动前消息（仅落盘）: {(e.get('text', '')[:30])}")
                return

            if agent_manager.is_running(ch):
                await web_client.chat_postMessage(
                    channel=ch, text="_正在工作中，请稍候。输入 `stop` 取消。_"
                )
                return

            get_queue(ch).enqueue(lambda: process_event(e, user_name or ""))

    # ── 同步落盘（事件处理器级别，确保不丢失） ──

    def _log_user_message(event: dict, store: ChannelStore, user_name: str | None = None):
        """在事件处理器中同步写入 log.jsonl，不入队列"""
        channel_id = event.get("channel", "")
        user = event.get("user", "")
        ts = event.get("ts", "")
        text = event.get("text", "")
        clean_text = re.sub(r"<@[A-Z0-9]+>", "", text or "").strip()
        has_files = bool(event.get("files"))

        # 处理附件（生成路径，后台下载）
        attachments = []
        if event.get("files"):
            attachments = store.process_attachments(channel_id, event["files"], ts)

        store.sync_log_message(channel_id, {
            "date": datetime.fromtimestamp(float(ts)).isoformat() if ts else datetime.now(timezone.utc).isoformat(),
            "ts": ts,
            "user": user,
            "userName": user_name,
            "text": clean_text,
            "attachments": attachments,
            "isBot": False,
        })

    socket_client.socket_mode_request_listeners.append(handle_socket_request)

    # ── Channel 消息回溯 ──

    async def backfill_all_channels():
        info("开始频道消息回溯...")

        channel_dirs = []
        try:
            for entry in working_dir.iterdir():
                if entry.is_dir() and not entry.name.startswith(".") and entry.name not in ("attachments", "events"):
                    channel_dirs.append(entry.name)
        except Exception:
            pass

        if not channel_dirs:
            info("没有需要回溯的频道")
            return

        total_messages = 0
        for channel_id in channel_dirs:
            log_path = working_dir / channel_id / "log.jsonl"
            if not log_path.exists():
                continue

            try:
                content = log_path.read_text("utf-8")
                lines = [l for l in content.strip().split("\n") if l]
                existing_ts: set[str] = set()
                for line in lines:
                    try:
                        import json
                        entry = json.loads(line)
                        if entry.get("ts"):
                            existing_ts.add(entry["ts"])
                    except Exception:
                        pass

                latest_ts = max(existing_ts) if existing_ts else ""

                # 从 Slack 拉取新消息
                all_messages = []
                cursor = None
                max_pages = 3

                for _page in range(max_pages):
                    kwargs = {
                        "channel": channel_id,
                        "limit": 1000,
                        "inclusive": False,
                    }
                    if latest_ts:
                        kwargs["oldest"] = latest_ts
                    if cursor:
                        kwargs["cursor"] = cursor
                    result = await web_client.conversations_history(**kwargs)
                    msgs = result.get("messages", [])
                    all_messages.extend(msgs)
                    cursor = (result.get("response_metadata") or {}).get("next_cursor") if hasattr(result, "response_metadata") else None
                    if not cursor:
                        break

                new_messages = []
                for msg in all_messages:
                    if not msg.get("ts") or msg["ts"] in existing_ts:
                        continue
                    if msg.get("user") == bot_user_id:
                        new_messages.append(msg)
                        continue
                    if msg.get("bot_id"):
                        continue
                    if msg.get("subtype") is not None and msg.get("subtype") != "file_share":
                        continue
                    if not msg.get("user"):
                        continue
                    if not msg.get("text") and (not msg.get("files") or len(msg.get("files", [])) == 0):
                        continue
                    new_messages.append(msg)

                new_messages.reverse()
                for msg in new_messages:
                    is_bot_msg = msg.get("user") == bot_user_id
                    uid = msg.get("user", "")
                    u_name = store.get_user_name(uid) if not is_bot_msg else None
                    attachment_list = store.process_attachments(channel_id, msg.get("files", []), msg["ts"]) if msg.get("files") else []
                    store.sync_log_message(channel_id, {
                        "date": datetime.fromtimestamp(float(msg["ts"])).isoformat(),
                        "ts": msg["ts"],
                        "user": "bot" if is_bot_msg else uid,
                        "userName": None if is_bot_msg else u_name,
                        "text": re.sub(r"<@[A-Z0-9]+>", "", msg.get("text", "")).strip(),
                        "attachments": attachment_list,
                        "isBot": is_bot_msg,
                    })

                if new_messages:
                    info(f"  #{channel_id}: 回溯了 {len(new_messages)} 条消息")
                    total_messages += len(new_messages)
            except Exception as e:
                warn(f"回溯频道 {channel_id} 失败", str(e))

        success(f"频道消息回溯完成，共 {total_messages} 条新消息")

    # ── 启动 ──

    # 事件系统
    events_watcher = create_events_watcher(str(working_dir), {
        "enqueue_event": lambda synthetic_event: _enqueue_event(synthetic_event, agent_manager, get_queue, web_client),
    })

    def _enqueue_event(synthetic_event, agent_mgr, queue_fn, web):
        queue = queue_fn(synthetic_event.get("channel", ""))
        if queue.size() >= 5:
            warn(f"事件队列已满 ({synthetic_event.get('channel', '')}), 丢弃: {(synthetic_event.get('text', '')[:50])}")
            return False
        info(f"入队事件: {synthetic_event.get('channel', '')}: {(synthetic_event.get('text', '')[:50])}")

        # 事件消息也同步落盘
        user_name = "@" + synthetic_event.get("text", "")[:20]
        e_ts = synthetic_event.get("ts", str(int(__import__("time").time() * 1000)))
        store.sync_log_message(synthetic_event.get("channel", ""), {
            "date": datetime.now(timezone.utc).isoformat(),
            "ts": e_ts,
            "user": "EVENT",
            "userName": "event",
            "text": synthetic_event.get("text", ""),
            "attachments": [],
            "isBot": False,
        })

        queue.enqueue(lambda: process_event(synthetic_event, "event"))
        return True

    events_watcher.start()

    # 频道消息回溯
    asyncio.ensure_future(backfill_all_channels())

    # 连接到 Slack
    await socket_client.connect()
    success(f"eriClaw Socket Mode 已连接")

    # 记录启动时间戳（之后的消息才处理，之前的不处理防重放）
    startup_ts = str(time.time())

    info(f"Sandbox: {sandbox_config.get('type', 'host')}{' (' + sandbox_config.get('container', '') + ')' if sandbox_config.get('type') == 'docker' else ''}")
    info(f"工作目录: {working_dir}")
    info(f"Bot: {bot_user_name} ({bot_user_id})")

    # 保持运行
    try:
        await asyncio.Event().wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        info("正在关闭...")
        events_watcher.stop()
        await socket_client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
