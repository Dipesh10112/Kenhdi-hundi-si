"""
master/logdb.py - Log database helper for checking and sending from DB
Ensures copied messages go strictly into the target Forum Topic with updated captions.
"""
import asyncio
from logger import LOGGER
from config import Config
from master.database import db_instance
from pyrogram.errors import FloodWait


async def check_and_send_from_db(
    bot,
    url,
    group_id,
    video_caption,
    pdf_caption,
    pdf_counter,
    video_counter,
    forum_id=None,
    is_pdf: bool = False,
    _attempt: int = 0,
):
    """Check if a file is already uploaded in LOG_CHANNEL DB and forward it into the target Forum Topic or Channel."""
    try:
        raw_log_chat = getattr(Config, "LOG_GROUP_ID", None) or getattr(Config, "LOG_CHANNEL", None)
        if not raw_log_chat:
            return False
        log_chat_id = int(str(raw_log_chat).strip())

        file_data = await db_instance.get_msg_id(url)
        if file_data:
            msg_id = int(file_data)
            target_caption = pdf_caption if is_pdf else video_caption
            try:
                copy_kwargs = {
                    "chat_id": int(group_id),
                    "from_chat_id": log_chat_id,
                    "message_id": msg_id,
                    "caption": target_caption,
                }
                if forum_id and int(forum_id) > 1:
                    copy_kwargs["message_thread_id"] = int(forum_id)
                copied_msg = await bot.copy_message(**copy_kwargs)
                return copied_msg or True
            except FloodWait as e:
                if _attempt >= 3:
                    LOGGER.error(f"FloodWait retry limit reached for msg_id={msg_id}")
                    return False
                LOGGER.warning(f"FloodWait: Sleeping {e.value}s (attempt {_attempt + 1}/3)")
                await asyncio.sleep(e.value)
                return await check_and_send_from_db(
                    bot,
                    url,
                    group_id,
                    video_caption,
                    pdf_caption,
                    pdf_counter,
                    video_counter,
                    forum_id,
                    is_pdf=is_pdf,
                    _attempt=_attempt + 1,
                )
            except Exception as e:
                LOGGER.warning(f"Log cache miss/error for msg_id={msg_id}: {e}")
                return False
        return False
    except Exception as e:
        LOGGER.error(f"check_and_send_from_db error: {e}")
        return False