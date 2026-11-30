#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Ghi nhớ những tin nhắn do CHÍNH BOT gửi.

Vì sao cần: tính năng "ai thả cảm xúc thì xoá tin" trước đây xoá cả tin của
người dùng (Telegram không cho biết tin đó của ai trong update reaction).
Giờ bot ghi lại id các tin nó gửi → chỉ xoá tin của bot, tin của người dùng
thì để nguyên.

Cách làm: bọc (wrap) các hàm send_* của class Bot đúng 1 lần lúc khởi động.
Không đổi code ở chỗ khác, không cần sửa từng lệnh.
"""

import functools
import logging
import time

log = logging.getLogger("khoaan.selfmsg")

# (chat_id, message_id) -> thời điểm gửi
SENT: dict[tuple[int, int], float] = {}
TTL = 3 * 86400          # nhớ 3 ngày (Telegram cho xoá tin trong 48h là chính)
MAX = 40000              # trần bộ nhớ

# Các hàm trả về Message / list[Message]
_METHODS = (
    "send_message",
    "send_photo",
    "send_video",
    "send_animation",
    "send_audio",
    "send_document",
    "send_voice",
    "send_video_note",
    "send_sticker",
    "send_media_group",
    "send_location",
    "send_contact",
    "send_poll",
    "send_dice",
    "send_copy",
    "copy_message",
    "forward_message",
    "send_cached_media",
    "edit_message_text",
    "edit_message_caption",
)


def mark(chat_id, message_id) -> None:
    """Ghi nhớ 1 tin bot vừa gửi."""
    try:
        key = (int(chat_id), int(message_id))
    except (TypeError, ValueError):
        return
    now = time.time()
    if len(SENT) > MAX:
        cutoff = now - TTL
        for k in [k for k, ts in SENT.items() if ts < cutoff]:
            SENT.pop(k, None)
        if len(SENT) > MAX:            # dọn xong vẫn đầy -> bỏ nửa cũ nhất
            for k in sorted(SENT, key=SENT.get)[: len(SENT) // 2]:
                SENT.pop(k, None)
    SENT[key] = now


def is_bot(chat_id, message_id, window: float = TTL) -> bool:
    """Tin này có phải bot gửi không?"""
    try:
        key = (int(chat_id), int(message_id))
    except (TypeError, ValueError):
        return False
    ts = SENT.get(key)
    return bool(ts) and (time.time() - ts) < window


def record(result) -> None:
    """Ghi nhớ kết quả trả về của 1 hàm send_*."""
    items = result if isinstance(result, (list, tuple)) else [result]
    for m in items:
        mid = getattr(m, "message_id", None)
        chat = getattr(m, "chat", None)
        cid = getattr(chat, "id", None)
        if mid and cid:
            mark(cid, mid)


def install() -> None:
    """Bọc class Bot — gọi 1 lần trong post_init."""
    try:
        from telegram import Bot
    except Exception as e:  # noqa: BLE001
        log.warning("không bọc được Bot: %s", e)
        return
    done = 0
    for name in _METHODS:
        orig = getattr(Bot, name, None)
        if orig is None or getattr(orig, "_selfmsg_wrapped", False):
            continue

        @functools.wraps(orig)
        async def wrapper(self, *args, _orig=orig, **kwargs):
            res = await _orig(self, *args, **kwargs)
            try:
                record(res)
            except Exception:  # noqa: BLE001
                pass
            return res

        wrapper._selfmsg_wrapped = True
        setattr(Bot, name, wrapper)
        done += 1
    log.info("selfmsg: đã bọc %d hàm gửi tin", done)
