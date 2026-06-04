"""
SlackContext — 管理 Slack 消息更新（带顺序链保证）

用于在 agent 运行过程中实时更新 Slack 消息，
展示思考过程、工具调用结果等。
"""

import asyncio

from src.log import warn


SLACK_MAX_LENGTH = 40000
TRUNCATION_NOTE = "\n\n_(message truncated, ask me to elaborate on specific parts)_"
THREAD_MAX_LENGTH = 20000
THREAD_TRUNCATION_NOTE = "\n\n_(truncated)_"


def _truncate_slack(text: str, max_len: int = SLACK_MAX_LENGTH, truncation_note: str = TRUNCATION_NOTE) -> str:
    if len(text) <= max_len:
        return text
    return text[:max_len - len(truncation_note)] + truncation_note


def create_slack_context(channel, web_client):
    message_ts = None
    thread_message_ts: list[str] = []
    accumulated_text = ""
    is_working = True
    update_chain = asyncio.Future()
    update_chain.set_result(None)

    working_indicator = " ..."

    async def update_slack(text):
        nonlocal message_ts
        truncated = _truncate_slack(text)
        if message_ts:
            await web_client.chat_update(channel=channel, ts=message_ts, text=truncated)
        else:
            res = await web_client.chat_postMessage(channel=channel, text=truncated)
            message_ts = res["ts"]

    async def _chain(coro):
        nonlocal update_chain
        prev = update_chain
        fut = asyncio.get_event_loop().create_future()

        async def _run():
            try:
                await prev
                result = await coro
                fut.set_result(result)
            except Exception as e:
                fut.set_exception(e)

        asyncio.ensure_future(_run())
        update_chain = fut
        await fut

    async def respond(text):
        async def _do():
            nonlocal accumulated_text
            try:
                accumulated_text = f"{accumulated_text}\n{text}" if accumulated_text else text
                accumulated_text = _truncate_slack(accumulated_text)
                display = accumulated_text + working_indicator if is_working else accumulated_text
                await update_slack(display)
            except Exception as e:
                warn("respond 错误", str(e))
        await _chain(_do())

    async def replace_message(text):
        async def _do():
            nonlocal accumulated_text
            try:
                accumulated_text = _truncate_slack(text)
                display = accumulated_text + working_indicator if is_working else accumulated_text
                await update_slack(display)
            except Exception as e:
                warn("replaceMessage 错误", str(e))
        await _chain(_do())

    async def respond_in_thread(text):
        async def _do():
            try:
                if message_ts:
                    truncated = _truncate_slack(text, THREAD_MAX_LENGTH, THREAD_TRUNCATION_NOTE)
                    res = await web_client.chat_postMessage(channel=channel, thread_ts=message_ts, text=truncated)
                    thread_message_ts.append(res["ts"])
            except Exception as e:
                warn("respondInThread 错误", str(e))
        await _chain(_do())

    async def set_working(working):
        async def _do():
            nonlocal is_working
            try:
                is_working = working
                if message_ts:
                    display = accumulated_text + working_indicator if is_working else accumulated_text
                    await web_client.chat_update(channel=channel, ts=message_ts, text=display)
            except Exception as e:
                warn("setWorking 错误", str(e))
        await _chain(_do())

    async def delete_message():
        async def _do():
            nonlocal message_ts
            try:
                # 先删 thread 消息（倒序）
                for t in reversed(thread_message_ts):
                    try:
                        await web_client.chat_delete(channel=channel, ts=t)
                    except Exception:
                        pass
                thread_message_ts.clear()
                # 再删主消息
                if message_ts:
                    await web_client.chat_delete(channel=channel, ts=message_ts)
                    message_ts = None
            except Exception as e:
                warn("deleteMessage 错误", str(e))
        await _chain(_do())

    async def upload_file(file_path: str, title: str | None = None):
        async def _do():
            try:
                from pathlib import Path
                full_path = Path(file_path)
                if not full_path.exists():
                    warn(f"uploadFile 文件不存在: {file_path}")
                    return
                file_content = full_path.read_bytes()
                file_name = title or full_path.name
                await web_client.files_upload_v2(channel=channel, file=file_content, filename=file_name, title=file_name)
            except Exception as e:
                warn("uploadFile 错误", str(e))
        await _chain(_do())

    async def flush():
        await update_chain

    return {
        "respond": respond,
        "replace_message": replace_message,
        "respond_in_thread": respond_in_thread,
        "set_working": set_working,
        "delete_message": delete_message,
        "upload_file": upload_file,
        "flush": flush,
    }
