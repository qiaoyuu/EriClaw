"""
FeishuContext — 管理飞书消息回复

飞书不支持编辑已发送消息，采用"回复"方式实现线程式交互。
每次更新发送一条新的回复消息。

所有 lark-oapi 同步调用通过 asyncio.to_thread() 运行在独立线程，
避免阻塞主事件循环。
"""

import asyncio
import json
from pathlib import Path

from src.log import warn


FEISHU_MAX_LENGTH = 40000
TRUNCATION_NOTE = "\n\n_(内容过长已截断)_"

# 支持的图片扩展名
_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}


def _is_image(path: str) -> bool:
    return Path(path).suffix.lower() in _IMAGE_EXTENSIONS


async def _upload_image(client, local_path: str) -> str | None:
    """上传本地图片到飞书，返回 image_key。"""
    from lark_oapi.api.im.v1 import (
        CreateImageRequest,
        CreateImageRequestBody,
    )

    path = Path(local_path)
    if not path.exists():
        warn(f"图片文件不存在: {local_path}")
        return None

    try:
        with open(path, "rb") as f:
            req = CreateImageRequest.builder() \
                .request_body(
                    CreateImageRequestBody.builder()
                        .image_type("message")
                        .image(f)
                        .build()
                ) \
                .build()
            resp = await asyncio.to_thread(client.im.v1.image.create, req)
            if resp.code == 0 and resp.data:
                return resp.data.image_key
            else:
                warn(f"图片上传失败: {resp.code} {resp.msg}")
    except Exception as e:
        warn(f"图片上传异常", str(e))
    return None


def _truncate(text: str, max_len: int = FEISHU_MAX_LENGTH) -> str:
    if len(text) <= max_len:
        return text
    return text[:max_len - len(TRUNCATION_NOTE)] + TRUNCATION_NOTE


def create_feishu_context(client, chat_id: str, root_message_id: str):
    """创建飞书消息上下文

    Args:
        client: lark-oapi Client 实例（同步）
        chat_id: 群/私聊 ID
        root_message_id: 用户原始消息的 message_id（用于回复）
    """
    reply_message_ids: list[str] = []
    accumulated_text = ""
    is_working = True

    async def _reply_text(text: str) -> str | None:
        """回复文本消息（在线程池运行，不阻塞事件循环）"""
        from lark_oapi.api.im.v1 import (
            ReplyMessageRequest,
            ReplyMessageRequestBody,
        )

        truncated = _truncate(text)
        content = json.dumps({"text": truncated}, ensure_ascii=False)

        req = ReplyMessageRequest.builder() \
            .message_id(root_message_id) \
            .request_body(
                ReplyMessageRequestBody.builder()
                    .msg_type("text")
                    .content(content)
                    .build()
            ) \
            .build()

        try:
            resp = await asyncio.to_thread(client.im.v1.message.reply, req)
            if resp.code == 0 and resp.data:
                mid = resp.data.message_id
                reply_message_ids.append(mid)
                return mid
            else:
                warn(f"飞书回复失败: {resp.code} {resp.msg}")
        except Exception as e:
            warn(f"飞书回复异常", str(e))
        return None

    async def _send_card(card_json: dict) -> str | None:
        """发送卡片消息"""
        from lark_oapi.api.im.v1 import (
            ReplyMessageRequest,
            ReplyMessageRequestBody,
        )

        req = ReplyMessageRequest.builder() \
            .message_id(root_message_id) \
            .request_body(
                ReplyMessageRequestBody.builder()
                    .msg_type("interactive")
                    .content(json.dumps(card_json, ensure_ascii=False))
                    .build()
            ) \
            .build()

        try:
            resp = await asyncio.to_thread(client.im.v1.message.reply, req)
            if resp.code == 0 and resp.data:
                mid = resp.data.message_id
                reply_message_ids.append(mid)
                return mid
            else:
                warn(f"飞书卡片回复失败: {resp.code} {resp.msg}")
        except Exception as e:
            warn(f"飞书卡片回复异常", str(e))
        return None

    async def respond(text: str):
        """追加内容（发送新回复，每条独立不累积）"""
        nonlocal accumulated_text
        accumulated_text = f"{accumulated_text}\n{text}" if accumulated_text else text
        if is_working:
            await _reply_text(text)

    async def replace_message(text: str):
        """替换内容（飞书不支持编辑，发新回复替代）"""
        nonlocal accumulated_text
        accumulated_text = _truncate(text)
        await _reply_text(accumulated_text)

    async def respond_in_thread(text: str):
        """在线程中回复"""
        await _reply_text(text)

    async def set_working(working: bool):
        """设置工作状态（飞书无loading态，仅记录状态）"""
        nonlocal is_working
        is_working = working

    async def delete_message():
        """删除所有已发送的回复消息"""
        from lark_oapi.api.im.v1 import DeleteMessageRequest
        for mid in reversed(reply_message_ids):
            try:
                req = DeleteMessageRequest.builder() \
                    .message_id(mid) \
                    .build()
                await asyncio.to_thread(client.im.v1.message.delete, req)
            except Exception:
                pass
        reply_message_ids.clear()

    async def upload_file(file_path: str, title: str | None = None):
        """上传文件/图片到会话（图片自动走图片 API）。"""
        from lark_oapi.api.im.v1 import (
            CreateFileRequest,
            CreateFileRequestBody,
            ReplyMessageRequest,
            ReplyMessageRequestBody,
        )

        full_path = Path(file_path)
        if not full_path.exists():
            warn(f"上传文件不存在: {file_path}")
            return

        file_name = title or full_path.name

        # 图片走图片 API
        if _is_image(file_path):
            image_key = await _upload_image(client, file_path)
            if image_key:
                content = json.dumps({"image_key": image_key})
                msg_req = ReplyMessageRequest.builder() \
                    .message_id(root_message_id) \
                    .request_body(
                        ReplyMessageRequestBody.builder()
                            .msg_type("image")
                            .content(content)
                            .build()
                    ) \
                    .build()
                await asyncio.to_thread(client.im.v1.message.reply, msg_req)
            return

        # 非图片走文件 API
        try:
            req = CreateFileRequest.builder() \
                .request_body(
                    CreateFileRequestBody.builder()
                        .file_type("stream")
                        .file_name(file_name)
                        .file(full_path.read_bytes())
                        .build()
                ) \
                .build()
            resp = await asyncio.to_thread(client.im.v1.file.create, req)
            if resp.code == 0 and resp.data:
                file_key = resp.data.file_key
                content = json.dumps({"file_key": file_key})
                msg_req = ReplyMessageRequest.builder() \
                    .message_id(root_message_id) \
                    .request_body(
                        ReplyMessageRequestBody.builder()
                            .msg_type("file")
                            .content(content)
                            .build()
                    ) \
                    .build()
                await asyncio.to_thread(client.im.v1.message.reply, msg_req)
            else:
                warn(f"上传文件失败: {resp.code} {resp.msg}")
        except Exception as e:
            warn(f"上传文件异常", str(e))

    async def flush():
        pass

    return {
        "respond": respond,
        "replace_message": replace_message,
        "respond_in_thread": respond_in_thread,
        "set_working": set_working,
        "delete_message": delete_message,
        "upload_file": upload_file,
        "flush": flush,
    }
