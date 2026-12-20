"""
plugins/command.py - Core Commands, Immediate /stop Unlock, Full Recovery (/reupload), /delbatch & Admin Access (/adduser)
Keeps original A-Z AppX selector & login flow untouched.
"""
import asyncio
import html
import os
import sys
from datetime import datetime
from pyrogram import Client, filters
from pyrogram.types import InlineKeyboardMarkup as KM, InlineKeyboardButton as KB
from config import Config
from constant import msg
from constant.buttom import get_contact_button
from listener import cancel_waiters, has_active_waiters
from master.database import db_instance
from modules.saved_batches import (
    handle_autoupload_command,
    handle_delbatch_command,
    handle_reupload_command,
)
from modules.tasks import stop_and_cleanup_batch


def _is_admin(user_id: int) -> bool:
    uid = int(user_id)
    for attr in ("ADMIN_ID", "OWNER_ID", "SUDO_USERS"):
        val = getattr(Config, attr, None)
        if isinstance(val, (list, tuple, set)) and uid in [int(x) for x in val if str(x).isdigit()]:
            return True
        if val and str(val).isdigit() and uid == int(val):
            return True
    return False


def _get_contact_button() -> KB:
    return get_contact_button()


# ==========================================
# 1. START & HELP COMMANDS
# ==========================================
@Client.on_message(filters.command("start"), group=-1)
async def start_msg(client, message):
    if not message.from_user:
        return

    user_id = message.from_user.id
    user_name = html.escape(message.from_user.first_name or "User")

    check_msg = await message.reply_text(
        "🔍 <b>Checking Access...</b>\n<i>Please wait while we verify your authorization.</i>"
    )
    await asyncio.sleep(0.8)

    is_allowed = await db_instance.is_user_authorized(user_id)
    if not is_allowed:
        denied_text = (
            f"🚫 <b>Access Denied!</b>\n\n"
            f"Hello <b>{user_name}</b> (<code>{user_id}</code>),\n"
            f"You are <b>not authorized</b> to use <b>LEO MEDIA DOWNLOADER</b>.\n\n"
            f"📩 <i>Tap the button below to contact the admin and request access (share your User ID: <code>{user_id}</code>).</i>\n\n"
            f"🛠 <i>Developer: LEO MEDIA DOWNLOADER</i>"
        )
        await check_msg.edit_text(
            denied_text,
            reply_markup=KM([[_get_contact_button()]]),
            disable_web_page_preview=True,
        )
        return

    buttons = KM(
        [
            [KB("📚 Select AppX / ClassX App", callback_data="appxlist")],
            [
                KB("📋 My Batches", callback_data="show_batch_list"),
                KB("❓ Help & Commands", callback_data="help"),
            ],
            [
                KB("📊 Bot Stats", callback_data="stats"),
                KB("⚖️ Legal Disclaimer", callback_data="legal"),
            ],
        ]
    )
    await check_msg.edit_text(
        msg.START_MSG,
        reply_markup=buttons,
        disable_web_page_preview=True,
    )


@Client.on_message(filters.command("help"), group=-1)
async def help_msg(client, message):
    if not message.from_user or not await db_instance.is_user_authorized(message.from_user.id):
        await message.reply_text(
            "🚫 <b>You are not authorized to use LEO MEDIA DOWNLOADER.</b>",
            reply_markup=KM([[_get_contact_button()]]),
        )
        return

    buttons = KM([[KB("🏠 Home", callback_data="home"), KB("❌ Close", callback_data="close")]])
    await message.reply_text(msg.HELP_MSG, reply_markup=buttons, disable_web_page_preview=True)


# ==========================================
# 2. STOP (/stop) & LOGIN/SETUP CANCEL (/cancel) COMMANDS
# ==========================================
@Client.on_message(filters.command("cancel"), group=-1)
async def cancel_prompt_cmd(client, message):
    if not message.from_user or not await db_instance.is_user_authorized(message.from_user.id):
        await message.reply_text(
            "🚫 <b>You are not authorized to use LEO MEDIA DOWNLOADER.</b>",
            reply_markup=KM([[get_contact_button()]]),
        )
        return

    if has_active_waiters(message.chat.id):
        cancel_waiters(message.chat.id)
        try:
            await message.delete()
        except Exception:
            pass
    else:
        await message.reply_text(
            "ℹ️ <b>Abhi koi active login/setup process nahi hai.</b>\n"
            "<i>Running batch rokne ke liye <code>/stop</code> use karein.</i>"
        )


@Client.on_message(filters.command("stop"), group=-1)
async def stop_batch_cmd(client, message):
    if not message.from_user or not await db_instance.is_user_authorized(message.from_user.id):
        await message.reply_text(
            "🚫 <b>You are not authorized to use LEO MEDIA DOWNLOADER.</b>",
            reply_markup=KM([[get_contact_button()]]),
        )
        return

    parts = (message.text or "").split()
    cid = parts[1].strip() if len(parts) >= 2 else None

    if cid:
        await stop_and_cleanup_batch(cid, user_id=message.from_user.id)
        await message.reply_text(
            f"🛑 <b>Batch Stopped &amp; Active Download Removed!</b>\n\n"
            f"📌 <b>Stopped Batch:</b> <code>{cid}</code>\n"
            f"🔓 <b>Active Lock Released:</b> Live progress card &amp; temp download delete ho chuke hain. Ab aap kabhi bhi <code>/reupload {cid}</code> ya <b>▶️ Resume</b> kar sakte hain.\n\n"
            f"🛠 <i>Developer: LEO MEDIA DOWNLOADER</i>"
        )
    else:
        stopped = await stop_and_cleanup_batch(None, user_id=message.from_user.id)
        if stopped:
            stopped_list = ", ".join(f"<code>{x}</code>" for x in stopped)
            await message.reply_text(
                f"🛑 <b>All Running Batches Stopped &amp; Removed!</b>\n\n"
                f"📌 <b>Batches:</b> {stopped_list}\n"
                f"🧹 <i>Live progress cards &amp; running download tasks delete kar diye gaye hain.</i>\n\n"
                f"🛠 <i>Developer: LEO MEDIA DOWNLOADER</i>"
            )
        else:
            await message.reply_text(
                "ℹ️ <b>Abhi koi batch running nahi hai.</b>"
            )


# ==========================================
# 3. SAVED BATCH COMMANDS (/reupload, /delbatch, /autoupload) -> modules/saved_batches.py
# ==========================================
@Client.on_message(filters.command(["reupload", "resend", "recover"]), group=-1)
async def reupload_batch_cmd(client, message):
    if not message.from_user or not await db_instance.is_user_authorized(message.from_user.id):
        await message.reply_text(
            "🚫 <b>You are not authorized to use LEO MEDIA DOWNLOADER.</b>",
            reply_markup=KM([[get_contact_button()]]),
        )
        return
    await handle_reupload_command(client, message)


@Client.on_message(filters.command(["delbatch", "deletebatch"]) & filters.private, group=-1)
async def del_batch_cmd(client, message):
    if not message.from_user or not await db_instance.is_user_authorized(message.from_user.id):
        await message.reply_text(
            "🚫 <b>You are not authorized to use LEO MEDIA DOWNLOADER.</b>",
            reply_markup=KM([[get_contact_button()]]),
        )
        return
    await handle_delbatch_command(client, message)


@Client.on_message(filters.command(["autoupload", "schedule", "setschedule"]), group=-1)
async def auto_upload_cmd(client, message):
    if not message.from_user or not await db_instance.is_user_authorized(message.from_user.id):
        await message.reply_text(
            "🚫 <b>You are not authorized to use LEO MEDIA DOWNLOADER.</b>",
            reply_markup=KM([[get_contact_button()]]),
        )
        return
    await handle_autoupload_command(client, message)


# ==========================================
# 4. ADMIN USER ACCESS CONTROL (/adduser, /deluser, /users)
# ==========================================
@Client.on_message(filters.command(["adduser", "auth"]), group=-1)
async def add_user_cmd(client, message):
    if not message.from_user:
        return
    if not _is_admin(message.from_user.id):
        await message.reply_text(f"🚫 <b>Admin Only!</b> (Your ID: <code>{message.from_user.id}</code>)")
        return

    parts = message.text.split()
    target_id = None
    days = 0

    if message.reply_to_message and message.reply_to_message.from_user:
        target_id = message.reply_to_message.from_user.id
        if len(parts) >= 2 and parts[1].isdigit():
            days = int(parts[1])
    elif len(parts) >= 2 and parts[1].lstrip("-").isdigit():
        target_id = int(parts[1])
        if len(parts) >= 3 and parts[2].isdigit():
            days = int(parts[2])

    if not target_id:
        await message.reply_text(
            "<b>ℹ️ Usage:</b>\n"
            "• <code>/adduser &lt;user_id&gt;</code> — Lifetime access\n"
            "• <code>/adduser &lt;user_id&gt; 30</code> — Access for 30 days"
        )
        return

    await db_instance.add_authorized_user(target_id, days=days, added_by=message.from_user.id)
    validity_txt = f"{days} Days" if days > 0 else "Lifetime ♾️"

    await message.reply_text(
        f"✅ <b>User Authorized Successfully!</b>\n\n"
        f"👤 <b>User ID:</b> <code>{target_id}</code>\n"
        f"⏳ <b>Validity:</b> {validity_txt}\n\n"
        f"🛠 <i>Developer: LEO MEDIA DOWNLOADER</i>"
    )

    try:
        await client.send_message(
            target_id,
            f"🎉 <b>Access Granted!</b>\n\n"
            f"You are now authorized to use <b>LEO MEDIA DOWNLOADER</b>.\n"
            f"⏳ <b>Validity:</b> {validity_txt}\n\n"
            f"Send <code>/start</code> to begin!"
        )
    except Exception:
        pass


@Client.on_message(filters.command(["deluser", "unauth", "removeuser"]), group=-1)
async def del_user_cmd(client, message):
    if not message.from_user or not _is_admin(message.from_user.id):
        return

    parts = message.text.split()
    target_id = None
    if message.reply_to_message and message.reply_to_message.from_user:
        target_id = message.reply_to_message.from_user.id
    elif len(parts) >= 2 and parts[1].lstrip("-").isdigit():
        target_id = int(parts[1])

    if not target_id:
        await message.reply_text("<b>ℹ️ Usage:</b> <code>/deluser &lt;user_id&gt;</code>")
        return

    removed = await db_instance.remove_authorized_user(target_id)
    if removed:
        await message.reply_text(f"🗑 <b>Access Revoked for User:</b> <code>{target_id}</code>")
    else:
        await message.reply_text(f"⚠️ User <code>{target_id}</code> was not in the authorized list.")


@Client.on_message(filters.command(["users", "userlist", "authusers"]), group=-1)
async def list_users_cmd(client, message):
    if not message.from_user or not _is_admin(message.from_user.id):
        return

    users = await db_instance.get_all_authorized_users()
    if not users:
        await message.reply_text("📭 <b>No extra authorized users found.</b>")
        return

    lines = ["<b>👥 Authorized Users List:</b>\n"]
    for idx, u in enumerate(users, 1):
        uid = u.get("user_id")
        exp = u.get("expires_at")
        if exp:
            try:
                exp_str = datetime.fromisoformat(exp).strftime("%d-%m-%Y")
            except Exception:
                exp_str = exp[:10]
        else:
            exp_str = "Lifetime ♾️"
        lines.append(f"{idx}. <code>{uid}</code> — ⏳ <i>{exp_str}</i>")

    lines.append("\n🛠 <i>Developer: LEO MEDIA DOWNLOADER</i>")
    await message.reply_text("\n".join(lines))


# ==========================================
# 5. UTILITY COMMANDS (/id, /legal, /restart)
# ==========================================
@Client.on_message(filters.command(["legal", "disclaimer"]), group=-1)
async def legal_disclaimer(client, message):
    buttons = KM([[KB("🏠 Home", callback_data="home"), KB("❌ Close", callback_data="close")]])
    await message.reply_text(msg.LEGAL_DISCLAIMER, reply_markup=buttons, disable_web_page_preview=True)


@Client.on_message(filters.command("id"), group=-1)
async def get_chat_id(client, message):
    chat_id = message.chat.id
    user_id = message.from_user.id if message.from_user else "N/A"
    thread_id = getattr(message, "message_thread_id", None)
    text = f"👤 <b>Your User ID:</b> <code>{user_id}</code>\n🆔 <b>Chat ID:</b> <code>{chat_id}</code>"
    if thread_id:
        text += f"\n🧵 <b>Topic ID:</b> <code>{thread_id}</code>"
    await message.reply_text(text)


@Client.on_message(filters.command("restart"), group=-1)
async def restart_handler(client, message):
    if not message.from_user or not _is_admin(message.from_user.id):
        return
    await message.reply_text("🔄 <b>Restarting LEO MEDIA DOWNLOADER...</b>")
    os.execl(sys.executable, sys.executable, *sys.argv)