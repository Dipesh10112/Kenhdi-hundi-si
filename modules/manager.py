"""
modules/manager.py - Group/topic management
Fixed argument order in save_topic(GROUP_ID, subjectname, forum_id) & duplicate topic prevention
"""
from pyrogram.enums import ChatType, ChatMemberStatus
from pyrogram.errors import ChatAdminRequired, ChatWriteForbidden
from master.database import db_instance
from logger import LOGGER


async def create_topic(bot, GROUP_ID, subjectname):
    """Create or retrieve an existing forum topic in a group without duplicates."""
    clean_subject = " ".join(str(subjectname or "General").split())
    try:
        # Check DB first to avoid creating duplicate topics
        existing_id = await db_instance.get_topic(GROUP_ID, clean_subject)
        if existing_id:
            return int(existing_id)

        result = await bot.create_forum_topic(int(GROUP_ID), clean_subject)
        forum_id = int(result.id)

        # Fixed order: (chat_id, subject_name, topic_id)
        await db_instance.save_topic(GROUP_ID, clean_subject, forum_id)
        LOGGER.info(f"[Topic Created] Group={GROUP_ID} | Subject='{clean_subject}' | ID={forum_id}")
        return forum_id
    except Exception as e:
        LOGGER.error(f"Error creating topic '{clean_subject}' in {GROUP_ID}: {e}")
        return None


async def set_chat(bot, GROUP_ID, editable1):
    """Verify bot has permissions in a group chat."""
    try:
        chat = await bot.get_chat(int(GROUP_ID))
        bot_member = await bot.get_chat_member(int(GROUP_ID), (await bot.get_me()).id)

        if chat.type in (ChatType.GROUP, ChatType.SUPERGROUP, ChatType.CHANNEL):
            is_admin = bool(getattr(bot_member, "privileges", None)) or (
                getattr(bot_member, "status", None) in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER)
            )
            if is_admin:
                return True
            else:
                await editable1.edit_text(
                    "<b>❌ Bot needs admin permissions in the group/channel!</b>"
                )
                return False
        else:
            await editable1.edit_text(
                "<b>❌ Invalid chat ID. Please provide a valid Group, Supergroup, or Channel ID.</b>"
            )
            return False
    except ChatAdminRequired:
        await editable1.edit_text(
            "<b>❌ Bot needs admin permissions in the group!</b>"
        )
        return False
    except ChatWriteForbidden:
        await editable1.edit_text(
            "<b>❌ Bot cannot write messages in this group!</b>"
        )
        return False
    except Exception as e:
        await editable1.edit_text(
            f"<b>❌ Error: {e}</b>"
        )
        return False