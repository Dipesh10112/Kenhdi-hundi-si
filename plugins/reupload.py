"""
plugins/reupload.py - Re-extract & re-send all lectures (including previously uploaded ones)
Supports instant copy from Log Channel cache or fresh download, plus optional new target group ID.
"""
import asyncio
import html
from pyrogram import Client, filters
from pyrogram.types import InlineKeyboardMarkup as KM
from constant.buttom import get_contact_button
from master.database import db_instance
from modules.tasks import start_live_stream_batch, ACTIVE_BATCHES
from modules.appx_master import get_user_id


@Client.on_message(filters.command(["reupload", "resend", "recover"]))
async def reupload_batch_cmd(client, message):
    if not message.from_user or not await db_instance.is_user_authorized(message.from_user.id):
        await message.reply_text(
            "🚫 <b>You are not authorized to use GUTS MEDIA DOWNLOADER.</b>",
            reply_markup=KM([[get_contact_button()]]),
        )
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
            "<i>Use this to re-send all lectures (including already uploaded ones) to the same or a new group:</i>\n",
        ]
        for b in batches:
            cid = b.get("course_id", "N/A")
            cname = html.escape(str(b.get("select", "Unknown"))[:35])
            gid = b.get("group_id", "N/A")
            tag = " <i>[User Deleted]</i>" if (db_instance.is_admin(uid) and b.get("user_deleted")) else ""
            lines.append(f"• <code>/reupload {cid}</code> — <b>{cname}</b> (Group: <code>{gid}</code>){tag}")

        lines.append("\n💡 <b>Send to a different group:</b>\n<code>/reupload &lt;batch_id&gt; &lt;new_group_id&gt;</code>")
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
    if not db_instance.is_batch_visible(uid, batch_doc):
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
    userid = get_user_id(token)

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
        f"<i>All lectures (including previously uploaded ones) are being sent to their subject topics.</i>\n\n"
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