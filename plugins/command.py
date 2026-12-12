"""
plugins/command.py - Core Commands, Immediate /stop Unlock, Full Recovery (/reupload), /delbatch & Admin Access (/adduser)
Keeps original A-Z AppX selector & login flow untouched.
"""
import asyncio
import base64
import html
import json
import os
import sys
from datetime import datetime
from pyrogram import Client, filters
from pyrogram.types import InlineKeyboardMarkup as KM, InlineKeyboardButton as KB
from config import Config
from constant import msg
from master.database import db_instance
from modules.tasks import (
    start_live_stream_batch,
    ACTIVE_BATCHES,
    request_stop_batch,
    delete_batch_data,
)


def _is_admin(user_id: int) -> bool:
    uid = int(user_id)
    for attr in ("ADMIN_ID", "OWNER_ID", "SUDO_USERS"):
        val = getattr(Config, attr, None)
        if isinstance(val, (list, tuple, set)) and uid in [int(x) for x in val if str(x).isdigit()]:
            return True
        if val and str(val).isdigit() and uid == int(val):
            return True
    return False


def _extract_userid_from_jwt(token: str) -> str:
    try:
        parts = token.replace("Bearer ", "").strip().split(".")
        if len(parts) >= 2:
            payload = parts[1] + "=" * (-len(parts[1]) % 4)
            data = json.loads(base64.urlsafe_b64decode(payload).decode("utf-8", errors="ignore"))
            for key in ("id", "user_id", "userid", "sub"):
                if data.get(key):
                    return str(data[key])
    except Exception:
        pass
    return ""


def _get_contact_button() -> KB:
    admin_username = getattr(Config, "ADMIN_USERNAME", "").strip().lstrip("@")
    if admin_username:
        return KB("💬 Contact Admin", url=f"https://t.me/{admin_username}")

    admin_id = getattr(Config, "ADMIN_ID", None) or getattr(Config, "OWNER_ID", None)
    if admin_id and str(admin_id).isdigit():
        return KB("💬 Contact Admin", url=f"tg://user?id={admin_id}")

    return KB("💬 Contact Admin", url="https://t.me/Telegram")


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
            f"You are <b>not authorized</b> to use <b>GUTS MEDIA DOWNLOADER</b>.\n\n"
            f"📩 <i>Tap the button below to contact the admin and request access (share your User ID: <code>{user_id}</code>).</i>\n\n"
            f"🛠 <i>Developer: GUTS MEDIA DOWNLOADER</i>"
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
            "🚫 <b>You are not authorized to use GUTS MEDIA DOWNLOADER.</b>",
            reply_markup=KM([[_get_contact_button()]]),
        )
        return

    buttons = KM([[KB("🏠 Home", callback_data="home"), KB("❌ Close", callback_data="close")]])
    await message.reply_text(msg.HELP_MSG, reply_markup=buttons, disable_web_page_preview=True)


# ==========================================
# 2. STOP / CANCEL COMMAND (IMMEDIATE UNLOCK)
# ==========================================
@Client.on_message(filters.command(["stop", "cancel"]), group=-1)
async def stop_batch_cmd(client, message):
    if not message.from_user or not await db_instance.is_user_authorized(message.from_user.id):
        await message.reply_text("🚫 <b>You are not authorized to use GUTS MEDIA DOWNLOADER.</b>")
        return

    parts = message.text.split()
    cid = parts[1].strip() if len(parts) >= 2 else None

    if cid:
        request_stop_batch(cid)
        await db_instance.save_batch_status(message.from_user.id, cid, "stopped")
        await message.reply_text(
            f"🛑 <b>Stop Signal Bhej Diya Gaya Hai!</b>\n\n"
            f"📌 <b>Stopped Batch:</b> <code>{cid}</code>\n"
            f"🔓 <b>Active Lock Released:</b> Ab aap turant <code>/reupload {cid}</code> chala sakte hain ya app select karke <b>Resume</b> kar sakte hain.\n\n"
            f"🛠 <i>Developer: GUTS MEDIA DOWNLOADER</i>"
        )
    else:
        stopped = request_stop_batch(None)
        if stopped:
            for b_id in stopped:
                await db_instance.save_batch_status(message.from_user.id, b_id, "stopped")
            stopped_list = ", ".join(f"<code>{x}</code>" for x in stopped)
            await message.reply_text(
                f"🛑 <b>All Running Batches Stopped & Unlocked!</b>\n\n"
                f"📌 <b>Batches:</b> {stopped_list}\n\n"
                f"🛠 <i>Developer: GUTS MEDIA DOWNLOADER</i>"
            )
        else:
            await message.reply_text("ℹ️ <b>Abhi koi batch running nahi hai.</b>")


# ==========================================
# 3. FULL BATCH RECOVERY (/reupload) & COMPLETE DELETE (/delbatch)
# ==========================================
def _is_batch_visible(user_id: int, b: dict | None) -> bool:
    return db_instance.is_batch_visible(user_id, b)


@Client.on_message(filters.command(["reupload", "resend", "recover"]), group=-1)
async def reupload_batch_cmd(client, message):
    if not message.from_user or not await db_instance.is_user_authorized(message.from_user.id):
        await message.reply_text("🚫 <b>You are not authorized to use GUTS MEDIA DOWNLOADER.</b>")
        return

    uid = message.from_user.id
    parts = message.text.split()
    if len(parts) < 2:
        batches = await db_instance.get_visible_batches(uid, limit=50)
        if not batches:
            await message.reply_text("📭 <b>No saved batches found in database.</b>")
            return

        lines = [
            "<b>♻️ Re-Upload / Recover Batch Lectures</b>\n",
            "<i>Re-send all lectures (including already uploaded ones) to the same or a new group:</i>\n",
        ]
        for b in batches:
            cid = b.get("course_id", "N/A")
            cname = html.escape(str(b.get("select", "Unknown"))[:35])
            gid = b.get("group_id", "N/A")
            tag = " <i>[User Deleted]</i>" if (db_instance.is_admin(uid) and b.get("user_deleted")) else ""
            lines.append(f"• <code>/reupload {cid}</code> — <b>{cname}</b> (Group: <code>{gid}</code>){tag}")

        lines.append("\n💡 <b>Send to a new group:</b>\n<code>/reupload &lt;batch_id&gt; &lt;new_group_id&gt;</code>")
        lines.append("\n🛠 <i>Developer: GUTS MEDIA DOWNLOADER</i>")
        await message.reply_text("\n".join(lines))
        return

    cid = parts[1].strip()
    new_group_id = parts[2].strip() if len(parts) >= 3 else None

    if cid in ACTIVE_BATCHES:
        await message.reply_text(
            f"⚠️ Batch <code>{cid}</code> is currently running!\nUse <code>/stop {cid}</code> first."
        )
        return

    query_ids = [cid, int(cid)] if cid.isdigit() else [cid]
    batch_doc = await db_instance.batches.find_one({"course_id": {"$in": query_ids}})
    if not _is_batch_visible(uid, batch_doc):
        await message.reply_text(f"❌ <b>Batch ID <code>{cid}</code> not found in your saved batches.</b>")
        return

    if new_group_id and new_group_id.lstrip("-").isdigit():
        await db_instance.batches.update_many(
            {"course_id": {"$in": query_ids}},
            {"$set": {"group_id": int(new_group_id)}}
        )
        target_group = new_group_id
    else:
        target_group = batch_doc.get("group_id", "N/A")

    api_base = batch_doc.get("api", "")
    token = batch_doc.get("token", "").replace("Bearer ", "").strip()
    userid = str(batch_doc.get("userid") or _extract_userid_from_jwt(token))

    if not (api_base and token):
        await message.reply_text(f"❌ <b>Missing API or Token for Batch <code>{cid}</code>.</b>")
        return

    course_name = html.escape(str(batch_doc.get("select", "Unknown")))
    await db_instance.save_batch_status(
        batch_doc.get("user_id", message.from_user.id), batch_doc["course_id"], "reuploading"
    )

    await message.reply_text(
        f"♻️ <b>Full Re-Upload Started!</b>\n\n"
        f"🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
        f"📚 <b>Batch:</b> {course_name}\n"
        f"👥 <b>Target Group:</b> <code>{target_group}</code>\n"
        f"⚡ <b>Mode:</b> Instant Log-Cache Forward + Live Fallback\n\n"
        f"🛠 <i>Developer: GUTS MEDIA DOWNLOADER</i>"
    )

    asyncio.create_task(
        start_live_stream_batch(
            bot=client,
            course_id=batch_doc["course_id"],
            api_base=api_base,
            token=token,
            userid=userid,
            force_reupload=True,
        )
    )


@Client.on_message(filters.command(["delbatch", "deletebatch"]) & filters.private, group=-1)
async def del_batch_cmd(client, message):
    if not message.from_user or not await db_instance.is_user_authorized(message.from_user.id):
        await message.reply_text("🚫 <b>You are not authorized to use GUTS MEDIA DOWNLOADER.</b>")
        return

    uid = message.from_user.id
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        batches = await db_instance.get_visible_batches(uid, limit=50)
        lines = [
            "⚠️ <b>Usage:</b> <code>/delbatch &lt;batch_id&gt;</code>\n",
            "<i>Isse batch aapke saved batches se delete ho jayega (Admin ke liye permanent delete hoga).</i>\n",
        ]
        if batches:
            lines.append("<b>📋 Saved Batches:</b>")
            for b in batches:
                cid = b.get("course_id", "N/A")
                cname = html.escape(str(b.get("select", "Unknown"))[:35])
                tag = " <i>[User Deleted]</i>" if (db_instance.is_admin(uid) and b.get("user_deleted")) else ""
                lines.append(f"• <code>/delbatch {cid}</code> — <b>{cname}</b>{tag}")
        return await message.reply_text("\n".join(lines))

    batch_id = parts[1].strip()
    query_ids = [batch_id, int(batch_id)] if batch_id.isdigit() else [batch_id]
    batch_doc = await db_instance.batches.find_one({"course_id": {"$in": query_ids}})
    if not _is_batch_visible(uid, batch_doc):
        return await message.reply_text(f"❌ <b>Batch ID <code>{batch_id}</code> not found in your saved batches.</b>")

    if db_instance.is_admin(uid):
        res = await delete_batch_data(batch_id, bot=client)
        await message.reply_text(
            f"🗑️ <b>Batch Permanently Deleted Everywhere!</b>\n\n"
            f"🆔 <b>Batch ID:</b> <code>{batch_id}</code>\n"
            f"📦 <b>Batch Configs Removed:</b> <code>{res['batches_deleted']}</code>\n"
            f"📄 <b>Upload History Cleared:</b> <code>{res['files_cleared']}</code>\n"
            f"🪵 <b>Log Cache Cleared:</b> <code>{res.get('msg_logs_cleared', 0)}</code>\n"
            f"🗂 <b>Topic Cache Cleared:</b> <code>{res['topics_cleared']}</code>\n\n"
            f"✅ <i>Ab yeh batch Admin aur sabhi Users ke paas se (Log Group cache samet) hat gaya hai.</i>"
        )
    else:
        request_stop_batch(batch_id)
        from modules.scheduler import cancel_batch_scheduler
        cancel_batch_scheduler(batch_id)
        await db_instance.soft_delete_batch_for_user(uid, batch_id)
        await message.reply_text(
            f"🗑️ <b>Batch Deleted!</b>\n\n"
            f"🆔 <b>Batch ID:</b> <code>{batch_id}</code>\n"
            f"✅ <i>Yeh batch aapke saved batches, reupload aur sabhi user lists se hata diya gaya hai.</i>"
        )


@Client.on_message(filters.command(["autoupload", "schedule", "setschedule"]), group=-1)
async def auto_upload_cmd(client, message):
    if not message.from_user or not await db_instance.is_user_authorized(message.from_user.id):
        await message.reply_text("🚫 <b>You are not authorized to use GUTS MEDIA DOWNLOADER.</b>")
        return

    from plugins.callbacks import apply_schedule_and_format, get_schedule_selector_keyboard

    uid = message.from_user.id
    parts = message.text.split(maxsplit=2)

    if len(parts) < 2 or not parts[1].strip():
        batches = await db_instance.get_visible_batches(uid, limit=50)
        if not batches:
            await message.reply_text("📭 <b>No saved batches found in database.</b>")
            return

        lines = [
            "<b>⏰ Daily Auto-Upload Scheduler</b>\n",
            "<i>Pehle se uploaded batches par daily auto-scan & upload set/update karein:</i>\n",
        ]
        for b in batches:
            cid = b.get("course_id", "N/A")
            cname = html.escape(str(b.get("select", "Unknown"))[:32])
            sched_val = str(b.get("time") or "").strip()
            sched_badge = f"⏰ <code>{sched_val} IST</code>" if sched_val else "⚪ <i>Not Set</i>"
            lines.append(f"• <code>{cid}</code> — <b>{cname}</b> ({sched_badge})")

        lines.append(
            "\n💡 <b>Usage:</b>\n"
            "• <code>/autoupload &lt;batch_id&gt; 21:30</code> — Daily IST time set karein\n"
            "• <code>/autoupload &lt;batch_id&gt; off</code> — Auto-upload band karein\n"
            "• <code>/autoupload &lt;batch_id&gt;</code> — Preset buttons kholein"
        )
        await message.reply_text(
            "\n".join(lines),
            reply_markup=KM([[KB("📋 My Batches", callback_data="show_batch_list")]]),
        )
        return

    cid = parts[1].strip()
    query_ids = [cid, int(cid)] if cid.isdigit() else [cid]
    batch_doc = await db_instance.batches.find_one({"course_id": {"$in": query_ids}})
    if not _is_batch_visible(uid, batch_doc):
        await message.reply_text(f"❌ <b>Batch ID <code>{cid}</code> not found in your saved batches.</b>")
        return

    cur_sched = str(batch_doc.get("time") or "").strip() or None
    if len(parts) < 3 or not parts[2].strip():
        cur_label = f"{cur_sched} IST" if cur_sched else "Not Set"
        cname = html.escape(str(batch_doc.get("select", "Unknown")))
        await message.reply_text(
            f"<b>⏰ Set Daily Auto-Upload Schedule</b>\n\n"
            f"🆔 <b>Batch ID:</b> <code>{cid}</code>\n"
            f"📚 <b>Name:</b> {cname}\n"
            f"📌 <b>Current Schedule:</b> <code>{cur_label}</code>\n\n"
            f"<i>Neeche se daily IST time select karein, Custom Time bhejein, ya command use karein:</i>\n"
            f"<code>/autoupload {cid} 21:30</code>",
            reply_markup=get_schedule_selector_keyboard(cid, current_time=cur_sched, include_back=True),
        )
        return

    raw_time = parts[2].strip()
    _, new_time, reply_text = await apply_schedule_and_format(client, cid, batch_doc, raw_time)
    await message.reply_text(
        reply_text,
        reply_markup=get_schedule_selector_keyboard(cid, current_time=new_time, include_back=True),
    )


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
        f"🛠 <i>Developer: GUTS MEDIA DOWNLOADER</i>"
    )

    try:
        await client.send_message(
            target_id,
            f"🎉 <b>Access Granted!</b>\n\n"
            f"You are now authorized to use <b>GUTS MEDIA DOWNLOADER</b>.\n"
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

    lines.append("\n🛠 <i>Developer: GUTS MEDIA DOWNLOADER</i>")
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
    await message.reply_text("🔄 <b>Restarting GUTS MEDIA DOWNLOADER...</b>")
    os.execl(sys.executable, sys.executable, *sys.argv)