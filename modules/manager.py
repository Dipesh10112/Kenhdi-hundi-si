"""
modules/manager.py - Group/topic management
Fixed argument order in save_topic(GROUP_ID, subjectname, forum_id) & duplicate topic prevention
"""
from pyrogram.enums import ChatType, ChatMemberStatus
from pyrogram.errors import ChatAdminRequired, ChatWriteForbidden
import html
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
            member_status = getattr(bot_member, "status", None)
            privs = getattr(bot_member, "privileges", None)
            is_owner = member_status == ChatMemberStatus.OWNER
            is_admin = bool(privs) or (member_status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER))
            if not is_admin:
                await editable1.edit_text(
                    "<blockquote><b>❌ ADMIN PERMISSION REQUIRED</b></blockquote>\n\n"
                    "Make sure this bot is an <b>Admin</b> in the target Group or Channel."
                )
                return False
            if not is_owner and privs is not None:
                if chat.type == ChatType.CHANNEL and getattr(privs, "can_post_messages", None) is False:
                    await editable1.edit_text(
                        "<blockquote><b>❌ POST PERMISSION REQUIRED</b></blockquote>\n\n"
                        "Target Channel me bot ko <b>Post Messages</b> admin permission dein."
                    )
                    return False
                if getattr(chat, "is_forum", False) and getattr(privs, "can_manage_topics", None) is False:
                    await editable1.edit_text(
                        "<blockquote><b>❌ MANAGE TOPICS PERMISSION REQUIRED</b></blockquote>\n\n"
                        "Target Forum Group me bot ko <b>Manage Topics</b> admin permission dein, warna topics create nahi honge."
                    )
                    return False
            return True
        else:
            await editable1.edit_text(
                "<blockquote><b>❌ INVALID CHAT ID</b></blockquote>\n\n"
                "Please provide a valid <b>Group</b>, <b>Supergroup</b>, or <b>Channel ID</b>."
            )
            return False
    except ChatAdminRequired:
        await editable1.edit_text(
            "<blockquote><b>❌ ADMIN PERMISSION REQUIRED</b></blockquote>\n\n"
            "Make sure this bot has <b>Admin</b> permissions in the target chat."
        )
        return False
    except ChatWriteForbidden:
        await editable1.edit_text(
            "<blockquote><b>❌ WRITE PERMISSION DENIED</b></blockquote>\n\n"
            "The bot cannot send messages in this group."
        )
        return False
    except Exception as e:
        await editable1.edit_text(
            f"<blockquote><b>❌ CHAT ACCESS ERROR</b></blockquote>\n\n<code>{html.escape(str(e))}</code>"
        )
        return False