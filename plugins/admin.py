"""
plugins/admin.py - Admin Access Control Commands (/adduser, /deluser, /users)
"""
from datetime import datetime
from pyrogram import Client, filters
from config import Config
from master.database import db_instance


def _is_admin(user_id: int) -> bool:
    uid = int(user_id)
    for attr in ("ADMIN_ID", "OWNER_ID", "SUDO_USERS"):
        val = getattr(Config, attr, None)
        if isinstance(val, (list, tuple, set)) and uid in [int(x) for x in val if str(x).isdigit()]:
            return True
        if val and str(val).isdigit() and uid == int(val):
            return True
    return False


@Client.on_message(filters.command(["adduser", "auth"]))
async def add_user_cmd(client, message):
    if not message.from_user or not _is_admin(message.from_user.id):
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
            "• <code>/adduser &lt;user_id&gt; 30</code> — Access for 30 days\n"
            "• Or reply to a user's message with <code>/adduser</code>"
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


@Client.on_message(filters.command(["deluser", "unauth", "removeuser"]))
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


@Client.on_message(filters.command(["users", "userlist", "authusers"]))
async def list_users_cmd(client, message):
    if not message.from_user or not _is_admin(message.from_user.id):
        return

    users = await db_instance.get_all_authorized_users()
    if not users:
        await message.reply_text("📭 <b>No extra authorized users found.</b> (Only Admin has access)")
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