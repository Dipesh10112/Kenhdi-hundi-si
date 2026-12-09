from pyrogram import Client, filters
from config import Config
from master.database import db_instance
from modules.tasks import request_stop_batch, ACTIVE_BATCHES


@Client.on_message(filters.command(["stop", "cancel"]))
async def stop_running_batch(client, message):
    admin_id = getattr(Config, "ADMIN_ID", None)
    if admin_id and message.from_user and str(message.from_user.id) != str(admin_id):
        return

    args = message.text.split(maxsplit=1)
    target_id = args[1].strip() if len(args) > 1 else None

    if not ACTIVE_BATCHES:
        await message.reply_text("ℹ️ <b>Abhi koi bhi batch running nahi hai.</b>")
        return

    stopped_ids = request_stop_batch(target_id)
    if not stopped_ids:
        running_list = "\n".join(
            f"• <code>{bid}</code> — {info.get('name', 'Unknown')}"
            for bid, info in ACTIVE_BATCHES.items()
        )
        await message.reply_text(
            f"❌ <b>Batch ID nahi mili.</b>\n\n"
            f"<b>Abhi yeh batches chal rahe hain:</b>\n{running_list}"
        )
        return

    for bid in stopped_ids:
        user_id = ACTIVE_BATCHES.get(bid, {}).get("user_id", message.chat.id)
        try:
            await db_instance.save_batch_status(user_id, bid, "stopped")
        except Exception:
            pass

    stopped_str = ", ".join(f"<code>{bid}</code>" for bid in stopped_ids)
    await message.reply_text(
        f"🛑 <b>Stop Signal Bhej Diya Gaya Hai!</b>\n\n"
        f"📌 <b>Stopped Batch:</b> {stopped_str}\n"
        f"⏳ Current file complete hote hi process turant ruk jayegi."
    )