"""
eriClaw — Feishu (Lark) 版本入口

飞书长连接（WebSocket）模式，无需公网地址。

架构说明：
  ws_client.start() 是同步阻塞调用（内部有自己的事件循环）。
  因此 ws client 运行在独立线程，主线程跑 asyncio 事件循环处理消息。
  事件回调通过 asyncio.run_coroutine_threadsafe() 桥接到主循环。
"""

import asyncio
import json
import os
import re
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(override=True)

from src.agent import AgentManager
from src.events import create_events_watcher
from src.feishu_context import create_feishu_context
from src.log import info, success, warn, error as log_error, bot_response
from src.sandbox import parse_sandbox_arg
from src.store import ChannelStore

import lark_oapi as lark
from lark_oapi.api.im.v1 import P2ImMessageReceiveV1


# ── 全局状态（供线程桥接使用） ──

_main_loop: asyncio.AbstractEventLoop | None = None


# ── CLI 参数 ──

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


# ── 频道队列 ──

class ChannelQueue:
    def __init__(self):
        self._queue: list = []
        self._processing = False

    def enqueue(self, work):
        self._queue.append(work)
        asyncio.ensure_future(self._process_next())

    def size(self):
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


# ── 发送消息 ──

def _send_text(lark_client, chat_id: str, text: str):
    """向飞书会话发送文本消息（同步，从 ws 线程调用）"""
    from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody

    content = json.dumps({"text": text}, ensure_ascii=False)
    req = (
        CreateMessageRequest.builder()
        .receive_id_type("chat_id")
        .request_body(
            CreateMessageRequestBody.builder()
            .receive_id(chat_id)
            .msg_type("text")
            .content(content)
            .build()
        )
        .build()
    )

    try:
        resp = lark_client.im.v1.message.create(req)
        if resp.code != 0:
            warn(f"发送消息失败: {resp.code} {resp.msg}")
    except Exception as e:
        warn(f"发送消息异常", str(e))


async def _send_text_async(lark_client, chat_id: str, text: str):
    """向飞书会话发送文本消息（通过线程池，避免阻塞事件循环）"""
    await asyncio.to_thread(_send_text, lark_client, chat_id, text)


# ── 用户/频道缓存 ──

async def _ensure_user_info(store, client, user_id: str) -> str:
    """懒获取用户信息，返回用户名"""
    name = store.get_user_name(user_id)
    if name:
        return name
    try:
        from lark_oapi.api.contact.v3 import GetUserRequest
        req = GetUserRequest.builder().user_id(user_id).user_id_type("open_id").build()
        resp = await asyncio.to_thread(client.contact.v3.user.get, req)
        if resp.code == 0 and resp.data and resp.data.user:
            u = resp.data.user
            store._users[user_id] = {
                "id": user_id,
                "name": u.name or "",
                "displayName": u.nickname or u.name or "",
            }
            return u.name or u.nickname or ""
        else:
            warn(f"获取用户信息失败: code={resp.code} msg={resp.msg}")
    except Exception as e:
        warn(f"获取用户信息异常: {user_id}", str(e))
    return ""


async def _ensure_chat_info(store, client, chat_id: str) -> str:
    """懒获取群信息，返回群名"""
    name = store.get_channel_name(chat_id)
    if name:
        return name
    try:
        from lark_oapi.api.im.v1 import GetChatRequest
        req = GetChatRequest.builder().chat_id(chat_id).build()
        resp = await asyncio.to_thread(client.im.v1.chat.get, req)
        if resp.code == 0 and resp.data and resp.data.chat:
            c = resp.data.chat
            store._channels[chat_id] = {
                "id": chat_id,
                "name": c.name or chat_id,
            }
            return c.name or ""
        else:
            warn(f"获取群信息失败: code={resp.code} msg={resp.msg}")
    except Exception as e:
        warn(f"获取群信息异常: {chat_id}", str(e))
    return ""


# ── 消息回溯 ──

async def backfill_channels(store, client, working_dir: str):
    """从飞书拉取历史消息，同步到 log.jsonl"""
    info("开始频道消息回溯...")
    channel_dirs = []
    try:
        for entry in Path(working_dir).iterdir():
            if entry.is_dir() and not entry.name.startswith(".") and entry.name not in ("attachments", "events"):
                channel_dirs.append(entry.name)
    except Exception:
        pass

    if not channel_dirs:
        info("没有需要回溯的频道")
        return

    from lark_oapi.api.im.v1 import ListMessageRequest

    total = 0
    for cid in channel_dirs:
        log_path = Path(working_dir) / cid / "log.jsonl"
        if not log_path.exists():
            continue

        try:
            # 获取已有消息的 ts 集合
            existing_ts: set[str] = set()
            for line in log_path.read_text("utf-8").strip().split("\n"):
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                    if entry.get("ts"):
                        existing_ts.add(entry["ts"])
                except Exception:
                    pass

            # 从飞书拉取消息
            page_token = None
            new_count = 0
            for _ in range(5):  # 最多 5 页
                builder = ListMessageRequest.builder() \
                    .container_id_type("chat") \
                    .container_id(cid) \
                    .sort_type("ByCreateTimeDesc") \
                    .page_size(50)
                if page_token:
                    builder.page_token(page_token)
                req = builder.build()
                resp = await asyncio.to_thread(client.im.v1.message.list, req)
                if resp.code != 0 or not resp.data:
                    break
                items = resp.data.items or []
                for msg in items:
                    msg_id = msg.message_id or ""
                    if msg_id in existing_ts:
                        continue
                    sender = msg.sender
                    sender_id = sender.id if sender else ""
                    sender_type = sender.sender_type if sender else ""
                    if sender_type == "bot":
                        continue

                    # 解析内容
                    body = msg.body
                    body_content = body.content if body else ""
                    text = ""
                    try:
                        content_dict = json.loads(body_content) if body_content else {}
                        text = content_dict.get("text", "") or ""
                    except Exception:
                        pass
                    clean_text = re.sub(r"@_user_1\s*", "", text).strip()

                    ts_ms = msg.create_time  # 毫秒时间戳（可能是 str）
                    if ts_ms:
                        try:
                            ts_int = int(ts_ms)
                        except (ValueError, TypeError):
                            ts_int = 0
                        ts_str = str(ts_int)
                        date_str = datetime.fromtimestamp(ts_int / 1000, tz=timezone.utc).isoformat()
                    else:
                        ts_str = ""
                        date_str = datetime.now(timezone.utc).isoformat()

                    store.sync_log_message(cid, {
                        "date": date_str,
                        "ts": msg_id,
                        "user": sender_id or "",
                        "userName": sender.sender_name if sender else "",
                        "text": clean_text,
                        "attachments": [],
                        "isBot": False,
                    })
                    existing_ts.add(msg_id)
                    new_count += 1

                if not resp.data.has_more:
                    break
                page_token = resp.data.page_token or ""

            if new_count > 0:
                info(f"  {cid}: 回溯了 {new_count} 条消息")
                total += new_count
        except Exception as e:
            warn(f"回溯频道 {cid} 失败", str(e))

    success(f"频道消息回溯完成，共 {total} 条新消息")


# ── 附件下载 ──

async def _download_feishu_attachments(client, message_id: str, files: list[dict], channel: str, working_dir: Path) -> list[dict]:
    """下载飞书消息中的文件附件"""
    from lark_oapi.api.im.v1 import GetMessageResourceRequest

    downloaded = []
    for f in files:
        file_key = f.get("file_key", "")
        msg_type = f.get("msg_type", "file")
        file_name = f.get("name", f"file_{file_key}")
        try:
            req = GetMessageResourceRequest.builder() \
                .message_id(message_id) \
                .file_key(file_key) \
                .type(msg_type) \
                .build()
            resp = await asyncio.to_thread(client.im.v1.message_resource.get, req)
            if resp.code == 0 and resp.file:
                local_dir = Path(working_dir) / channel / "attachments"
                local_dir.mkdir(parents=True, exist_ok=True)
                local_path = local_dir / file_name
                data = resp.file.read()
                local_path.write_bytes(data)
                relative = f"{channel}/attachments/{file_name}"
                info(f"已下载附件: {file_name} -> {relative}")
                downloaded.append({"original": file_name, "local": relative})
            else:
                warn(f"下载附件失败: code={resp.code} msg={resp.msg} file={file_key}")
        except Exception as e:
            warn(f"下载附件异常: {file_name}", str(e))
    return downloaded


# ── 主流程 ──

def main():
    global _main_loop
    _main_loop = asyncio.new_event_loop()
    asyncio.set_event_loop(_main_loop)

    working_dir, sandbox_config = parse_args()

    app_id = os.environ.get("FEISHU_APP_ID")
    app_secret = os.environ.get("FEISHU_APP_SECRET")

    if not app_id or not app_secret:
        print("缺少 FEISHU_APP_ID 或 FEISHU_APP_SECRET")
        sys.exit(1)

    if not working_dir.exists():
        working_dir.mkdir(parents=True)

    # ── 飞书客户端（同步） ──

    client = (
        lark.Client.builder()
        .app_id(app_id)
        .app_secret(app_secret)
        .log_level(lark.LogLevel.ERROR)
        .build()
    )

    store = ChannelStore(str(working_dir))

    # ── Bot 信息（直接用 app_id）──

    bot_user_id = app_id
    success(f"飞书 Bot 就绪 ({bot_user_id})")

    # ── Agent Manager（异步初始化） ──

    agent_manager = AgentManager(str(working_dir), sandbox_config)
    _main_loop.run_until_complete(agent_manager.init())

    startup_ts = str(int(time.time() * 1000))

    # ── 消息处理 ──

    async def process_event(event: dict, user_name: str = ""):
        channel = event.get("channel", "")
        user = event.get("user", "")
        text = event.get("text", "")
        ts = event.get("ts", "")
        files = event.get("files") or []

        is_dm = event.get("channel_type") == "p2p"
        clean_text = re.sub(r"@_user_1\s*", "", text or "").strip()
        ctx_name = f"DM:{user}" if is_dm else channel

        info(f"[{ctx_name}] {clean_text[:100] or '(file share)'}")

        if clean_text.lower() in ("stop", "/stop"):
            if agent_manager.is_running(channel):
                agent_manager.abort(channel)
                await _send_text_async(client, channel, "_已停止_")
            else:
                await _send_text_async(client, channel, "_没有正在运行的任务_")
            return

        if clean_text.lower() in ("/new", "/reset", "/clear"):
            if agent_manager.is_running(channel):
                await _send_text_async(client, channel, "_正在运行中，请先 stop_")
                return
            runner = agent_manager.get_channel(channel)
            runner.clear_session()
            await _send_text_async(client, channel, "_上下文已清理，开始新会话_")
            return

        ctx = create_feishu_context(client, channel, ts)

        try:
            await ctx["respond"]("_Thinking..._")

            now = datetime.now(timezone.utc).isoformat()
            formatted_message = f"[{now}] [{user_name or user}]: {clean_text}"

            # 下载飞书附件
            if files:
                downloaded = await _download_feishu_attachments(client, ts, files, channel, working_dir)
                if downloaded:
                    attachment_lines = [f"{working_dir}/{a['local']}" for a in downloaded]
                    formatted_message += "\n\n<attachments>\n" + "\n".join(attachment_lines) + "\n</attachments>"

            runner = agent_manager.get_channel(channel)
            response = await runner.run(formatted_message, ctx, ts, user=user)

            await ctx["flush"]()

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

    # ── 飞书事件处理（从 ws 线程回调） ──

    def handle_message(data: P2ImMessageReceiveV1):
        """ws 线程回调 — 通过 asyncio.run_coroutine_threadsafe 桥接到主循环"""
        global _main_loop

        event = data.event
        message = event.message
        sender = event.sender

        if not message or not sender:
            return

        chat_type = event.message.chat_type
        chat_id = event.message.chat_id
        message_id = event.message.message_id
        msg_type = event.message.message_type
        content_str = event.message.content or "{}"
        sender_id = sender.sender_id
        user_id = sender_id.open_id if sender_id else ""

        try:
            content = json.loads(content_str)
        except json.JSONDecodeError:
            content = {}

        # 提取文本/文件信息
        text = ""
        files = []
        if msg_type == "text":
            text = content.get("text", "")
        elif msg_type in ("file", "audio", "media"):
            file_key = content.get("file_key", "")
            file_name = content.get("file_name", f"{msg_type}_{message_id}")
            if file_key:
                files.append({"file_key": file_key, "name": file_name, "msg_type": msg_type})
        elif msg_type == "image":
            image_key = content.get("image_key", "")
            if image_key:
                files.append({"file_key": image_key, "name": f"image_{message_id}.png", "msg_type": "image"})

        # 群聊未 @bot 则跳过
        if chat_type == "group":
            mention_entities = message.mentions or []
            is_mention = any(
                getattr(m, "key", "") == bot_user_id or getattr(m, "name", "") == "eri"
                for m in mention_entities
            )
            if not is_mention:
                return

        # 查用户（缓存已有则直接取）
        user_name = store.get_user_name(user_id) or ""

        # 落盘
        ts_str = str(int(time.time() * 1000))
        store.sync_log_message(chat_id, {
            "date": datetime.now(timezone.utc).isoformat(),
            "ts": ts_str,
            "user": user_id,
            "userName": user_name or user_id,
            "text": text,
            "attachments": [],
            "isBot": False,
        })

        if startup_ts and ts_str < startup_ts:
            info(f"[{chat_id}] 跳过启动前消息: {text[:30]}")
            return

        if agent_manager.is_running(chat_id):
            asyncio.run_coroutine_threadsafe(
                _send_text_async(client, chat_id, "_正在工作中，请稍候。输入 `stop` 取消。_"),
                _main_loop,
            )
            return

        feishu_event = {
            "type": "message",
            "channel": chat_id,
            "user": user_id,
            "text": text,
            "ts": message_id,
            "channel_type": chat_type,
            "files": files,
        }

        async def _enqueue_and_process():
            # 在主循环中懒获取用户/频道信息
            actual_user_name = user_name or await _ensure_user_info(store, client, user_id)
            await _ensure_chat_info(store, client, chat_id)
            get_queue(chat_id).enqueue(lambda: process_event(feishu_event, actual_user_name or ""))

        asyncio.run_coroutine_threadsafe(_enqueue_and_process(), _main_loop)

    # ── 事件分发器 ──

    event_handler = (
        lark.EventDispatcherHandler.builder("", "")
        .register_p2_im_message_receive_v1(handle_message)
        .build()
    )

    # ── 事件文件系统 ──

    events_watcher = create_events_watcher(str(working_dir), {
        "enqueue_event": lambda synthetic_event: _enqueue_sync(
            synthetic_event, agent_manager, get_queue, client, store, process_event
        ),
    })

    def _enqueue_sync(synthetic_event, agent_mgr, queue_fn, lark_client, st, proc):
        queue = queue_fn(synthetic_event.get("channel", ""))
        if queue.size() >= 5:
            warn(f"事件队列已满, 丢弃")
            return False
        info(f"入队事件: {synthetic_event.get('channel', '')}: {synthetic_event.get('text', '')[:50]}")

        e_ts = synthetic_event.get("ts", str(int(time.time() * 1000)))
        st.sync_log_message(synthetic_event.get("channel", ""), {
            "date": datetime.now(timezone.utc).isoformat(),
            "ts": e_ts,
            "user": "EVENT",
            "userName": "event",
            "text": synthetic_event.get("text", ""),
            "attachments": [],
            "isBot": False,
        })

        async def _enqueue():
            get_queue(synthetic_event.get("channel", "")).enqueue(
                lambda: proc(synthetic_event, "event")
            )

        asyncio.run_coroutine_threadsafe(_enqueue(), _main_loop)
        return True

    events_watcher.start()

    # ── 后台回溯历史消息 ──

    asyncio.ensure_future(backfill_channels(store, client, str(working_dir)))

    # ── 启动 WS 长连接（在后台线程） ──

    ws_client = lark.ws.Client(
        app_id,
        app_secret,
        event_handler=event_handler,
        log_level=lark.LogLevel.INFO,
    )

    info(f"Sandbox: {sandbox_config.get('type', 'host')}")
    info(f"工作目录: {working_dir}")

    ws_thread = threading.Thread(target=ws_client.start, daemon=True, name="feishu-ws")
    ws_thread.start()
    success("飞书 WebSocket 长连接已启动")

    # ── 保持主线程运行 ──

    try:
        _main_loop.run_forever()
    except KeyboardInterrupt:
        info("正在关闭...")
        events_watcher.stop()
        ws_client.stop()
        _main_loop.stop()


if __name__ == "__main__":
    main()
