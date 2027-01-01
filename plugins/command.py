"""
plugins/command.py - Core Commands, Immediate /stop Unlock, Full Recovery (/reupload), /delbatch & Admin Access (/adduser)
Keeps original A-Z AppX selector & login flow untouched.
"""
import asyncio
import html
import os
import sys
from datetime import datetime, timezone
from pyrogram import Client, filters
from config import Config
from constant import msg
from constant.buttom import KB, KM, edit_ui_message, get_contact_button, get_start_menu_keyboard, send_ui_message
from listener import cancel_waiters, has_active_waiters
from master.database import db_instance
from modules.saved_batches import (
    handle_autoupload_command,
    handle_cleandups_command,
    handle_delbatch_command,
    handle_deleted_batches_command,
    handle_reupload_command,
)
from modules.shortener import (
    build_verification_prompt,
    format_hours_label,
    format_ist_datetime,
    parse_shortener_site_input,
    render_shortener_admin_panel,
)
from modules.tasks import stop_and_cleanup_batch
from modules.ui_editor import render_ui_panel, send_start_screen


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


async def _require_verified_or_prompt(client, message, edit_msg=None, extra_notice: str = "") -> bool:
    """Return True if user is authorized; else send/edit URL-shortener verification prompt."""
    if not message.from_user:
        return False
    uid = message.from_user.id
    if await db_instance.is_user_authorized(uid):
        return True

    uname = message.from_user.first_name or "User"
    prompt_text, prompt_kb = await build_verification_prompt(
        client, uid, user_name=uname, extra_notice=extra_notice
    )
    if edit_msg:
        await edit_ui_message(
            client,
            edit_msg,
            prompt_text,
            reply_markup=prompt_kb,
            disable_web_page_preview=True,
        )
    else:
        await send_ui_message(
            client,
            message,
            prompt_text,
            reply_markup=prompt_kb,
            disable_web_page_preview=True,
        )
    return False


# ==========================================
# 1. START & HELP COMMANDS
# ==========================================
@Client.on_message(filters.command("start"), group=-1)
async def start_msg(client, message):
    if not message.from_user:
        return

    user_id = message.from_user.id
    user_name = html.escape(message.from_user.first_name or "User")
    payload = ""
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) == 2:
        payload = parts[1].strip()

    if payload.startswith("verify_"):
        check_msg = await message.reply_text(
            "<blockquote><b>🔍 CHECKING ACCESS...</b></blockquote>\n"
            "<i>Verifying your authorization, please wait.</i>"
        )
        v_token = payload[len("verify_"):].strip()
        v_res = await db_instance.consume_verify_token(user_id, v_token)
        if v_res.get("ok"):
            hrs_lbl = format_hours_label(v_res.get("hours", 4.0))
            exp_lbl = format_ist_datetime(v_res.get("expires_at"))
            await send_start_screen(
                client,
                message,
                is_admin=_is_admin(user_id),
                caption_prefix=(
                    f"<blockquote><b>✅ VERIFICATION SUCCESSFUL</b>\n"
                    f"👤 <b>User:</b> {user_name} (<code>{user_id}</code>)\n"
                    f"⏳ <b>Access:</b> <code>{hrs_lbl}</code>\n"
                    f"🕒 <b>Valid Till:</b> <code>{exp_lbl}</code></blockquote>\n\n"
                ),
                replace_msg=check_msg,
            )
            return

        reason_map = {
            "already_used": "⚠️ <b>Link Already Used</b>\n<i>Yeh verification link pehle hi use ho chuka hai. Naya link open karein:</i>",
            "wrong_user": "🚫 <b>Invalid User Link</b>\n<i>Yeh verification link kisi aur user ke liye bana tha. Apna link open karein:</i>",
            "expired_link": "⌛ <b>Verification Link Expired</b>\n<i>Link expire ho gaya hai. Naya verification link open karein:</i>",
            "invalid": "❌ <b>Invalid Verification Token</b>\n<i>Niche diye button se dobara verify karein:</i>",
        }
        notice = reason_map.get(v_res.get("reason"), reason_map["invalid"])
        if await db_instance.is_user_authorized(user_id):
            await send_start_screen(client, message, is_admin=_is_admin(user_id), replace_msg=check_msg)
            return
        await _require_verified_or_prompt(client, message, edit_msg=check_msg, extra_notice=notice)
        return

    if not await _require_verified_or_prompt(client, message):
        return

    await send_start_screen(client, message, is_admin=_is_admin(user_id))


@Client.on_message(filters.command("help"), group=-1)
async def help_msg(client, message):
    if not await _require_verified_or_prompt(client, message):
        return

    buttons = KM([[KB("🏠 Home", callback_data="home", style="primary"), KB("❌ Close", callback_data="close", style="danger")]])
    await send_ui_message(client, message, msg.HELP_MSG, reply_markup=buttons, disable_web_page_preview=True)


# ==========================================
# 2. STOP (/stop) & LOGIN/SETUP CANCEL (/cancel) COMMANDS
# ==========================================
@Client.on_message(filters.command("cancel"), group=-1)
async def cancel_prompt_cmd(client, message):
    if not await _require_verified_or_prompt(client, message):
        return

    if has_active_waiters(message.chat.id):
        cancel_waiters(message.chat.id)
        try:
            await message.delete()
        except Exception:
            pass
    else:
        await message.reply_text(
            "<blockquote><b>ℹ️ NO ACTIVE PROMPT</b></blockquote>\n\n"
            "Abhi koi login ya setup prompt active nahi hai.\n"
            "<i>Running download rokne ke liye <code>/stop</code> use karein.</i>"
        )


@Client.on_message(filters.command("stop"), group=-1)
async def stop_batch_cmd(client, message):
    if not await _require_verified_or_prompt(client, message):
        return

    parts = (message.text or "").split()
    cid = parts[1].strip() if len(parts) >= 2 else None
    uid = message.from_user.id

    if cid:
        stopped = await stop_and_cleanup_batch(cid, user_id=uid, enforce_owner=True)
        if not stopped:
            await message.reply_text(
                f"<blockquote><b>🚫 CANNOT STOP BATCH</b></blockquote>\n\n"
                f"Batch <code>{html.escape(cid)}</code> nahi mila ya yeh aapka batch nahi hai."
            )
            return
        await message.reply_text(
            f"<blockquote><b>🛑 BATCH STOPPED</b></blockquote>\n\n"
            f"<blockquote>🆔 <b>Batch ID:</b> <code>{html.escape(cid)}</code>\n"
            f"🔓 <b>Status:</b> Active download &amp; progress cards removed</blockquote>\n\n"
            f"💡 <i>Aap kabhi bhi <code>/reupload {html.escape(cid)}</code> ya <b>Resume</b> kar sakte hain.</i>"
        )
    else:
        stopped = await stop_and_cleanup_batch(None, user_id=uid, enforce_owner=True)
        if stopped:
            stopped_list = ", ".join(f"<code>{html.escape(x)}</code>" for x in stopped)
            await message.reply_text(
                f"<blockquote><b>🛑 {'ALL ' if _is_admin(uid) else ''}RUNNING BATCHES STOPPED</b></blockquote>\n\n"
                f"<blockquote>📌 <b>Batches:</b> {stopped_list}\n"
                f"🧹 <b>Cleanup:</b> Progress cards &amp; temp files removed</blockquote>"
            )
        else:
            await message.reply_text(
                "<blockquote><b>ℹ️ NO RUNNING BATCHES</b></blockquote>\n\n"
                "<i>Abhi aapka koi bhi batch download chal nahi raha hai.</i>"
            )


# ==========================================
# 3. SAVED BATCH COMMANDS (/reupload, /delbatch, /autoupload) -> modules/saved_batches.py
# ==========================================
@Client.on_message(filters.command(["reupload", "resend", "recover"]), group=-1)
async def reupload_batch_cmd(client, message):
    if not await _require_verified_or_prompt(client, message):
        return
    await handle_reupload_command(client, message)


@Client.on_message(filters.command(["delbatch", "deletebatch"]) & filters.private, group=-1)
async def del_batch_cmd(client, message):
    if not await _require_verified_or_prompt(client, message):
        return
    await handle_delbatch_command(client, message)


@Client.on_message(filters.command(["autoupload", "schedule", "setschedule"]), group=-1)
async def auto_upload_cmd(client, message):
    if not await _require_verified_or_prompt(client, message):
        return
    await handle_autoupload_command(client, message)


@Client.on_message(filters.command(["cleandups", "dedup", "scandups"]), group=-1)
async def clean_dups_cmd(client, message):
    if not await _require_verified_or_prompt(client, message):
        return
    await handle_cleandups_command(client, message)


@Client.on_message(filters.command(["deleted", "delete_logs", "deletedbatches"]), group=-1)
async def deleted_batches_cmd(client, message):
    if not message.from_user or not _is_admin(message.from_user.id):
        await message.reply_text("<blockquote><b>🚫 ADMIN ONLY</b></blockquote>\n<i>Yeh command sirf Admin ke liye hai.</i>")
        return
    await handle_deleted_batches_command(client, message)


# ==========================================
# 4. ADMIN USER ACCESS CONTROL (/adduser, /deluser, /users)
# ==========================================
@Client.on_message(filters.command(["adduser", "auth"]), group=-1)
async def add_user_cmd(client, message):
    if not message.from_user:
        return
    if not _is_admin(message.from_user.id):
        await message.reply_text(
            f"<blockquote><b>🚫 ADMIN ONLY</b></blockquote>\n"
            f"Your User ID: <code>{message.from_user.id}</code>"
        )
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
            "<blockquote><b>ℹ️ ADD USER USAGE</b></blockquote>\n\n"
            "• <code>/adduser &lt;user_id&gt;</code> — Lifetime access\n"
            "• <code>/adduser &lt;user_id&gt; 30</code> — 30 days access"
        )
        return

    await db_instance.add_authorized_user(target_id, days=days, added_by=message.from_user.id)
    validity_txt = f"{days} Days" if days > 0 else "Lifetime ♾️"

    await message.reply_text(
        f"<blockquote><b>✅ USER AUTHORIZED</b></blockquote>\n\n"
        f"<blockquote>👤 <b>User ID:</b> <code>{target_id}</code>\n"
        f"⏳ <b>Validity:</b> <code>{validity_txt}</code></blockquote>"
    )

    try:
        await client.send_message(
            target_id,
            f"<blockquote><b>🎉 ACCESS GRANTED</b></blockquote>\n\n"
            f"You are now authorized to use <b>LEO MEDIA DOWNLOADER</b>.\n"
            f"⏳ <b>Validity:</b> <code>{validity_txt}</code>\n\n"
            f"<i>Send /start to open the main menu.</i>"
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
        await message.reply_text("<blockquote><b>ℹ️ Usage:</b> <code>/deluser &lt;user_id&gt;</code></blockquote>")
        return

    removed = await db_instance.remove_authorized_user(target_id)
    if removed:
        await message.reply_text(f"<blockquote><b>🗑 ACCESS REVOKED</b>\n👤 User ID: <code>{target_id}</code></blockquote>")
    else:
        await message.reply_text(f"<blockquote><b>⚠️ NOT FOUND</b>\nUser <code>{target_id}</code> is not in the authorized list.</blockquote>")


@Client.on_message(filters.command(["users", "userlist", "authusers"]), group=-1)
async def list_users_cmd(client, message):
    if not message.from_user or not _is_admin(message.from_user.id):
        return

    users = await db_instance.get_all_authorized_users()
    if not users:
        await message.reply_text("<blockquote><b>📭 NO AUTHORIZED USERS</b>\n<i>No extra users have been authorized yet.</i></blockquote>")
        return

    lines = [f"<blockquote><b>👥 AUTHORIZED USERS ({len(users)})</b></blockquote>\n"]
    now_utc = datetime.now(timezone.utc)
    for idx, u in enumerate(users, 1):
        uid = u.get("user_id")
        exp = u.get("expires_at")
        tag = " • Shortener" if u.get("verified_via") == "shortener" else ""
        if exp:
            try:
                exp_dt = datetime.fromisoformat(exp)
                if exp_dt.tzinfo is None:
                    exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                rem_sec = int((exp_dt - now_utc).total_seconds())
                if rem_sec <= 0:
                    exp_str = f"Expired{tag}"
                elif rem_sec < 86400:
                    hrs, rem_m = divmod(rem_sec // 60, 60)
                    exp_str = f"{hrs}h {rem_m}m left{tag}"
                else:
                    exp_str = f"{exp_dt.strftime('%d-%m-%Y')}{tag}"
            except Exception:
                exp_str = f"{exp[:10]}{tag}"
        else:
            exp_str = "Lifetime ♾️"
        lines.append(f"{idx}. <code>{uid}</code> — ⏳ <i>{exp_str}</i>")

    await message.reply_text("\n".join(lines))


@Client.on_message(filters.command(["shortener", "verifyconfig"]), group=-1)
async def shortener_config_cmd(client, message):
    if not message.from_user or not _is_admin(message.from_user.id):
        return

    raw = (message.text or "").strip()
    parts = raw.split(maxsplit=2)
    notice = ""

    if len(parts) >= 2:
        sub = parts[1].strip().lower()
        if sub in ("on", "enable", "true", "1"):
            cfg = await db_instance.update_shortener_config(enabled=True)
            notice = f"✅ <b>Shortener Enabled ({format_hours_label(cfg['expire_hours'])})</b>"
        elif sub in ("off", "disable", "false", "0"):
            cfg = await db_instance.update_shortener_config(enabled=False)
            notice = "🚫 <b>Shortener Disabled!</b>"
        elif sub in ("hours", "hour", "time") and len(parts) >= 3:
            try:
                hrs = float(parts[2].strip())
                if hrs <= 0:
                    raise ValueError()
                cfg = await db_instance.update_shortener_config(expire_hours=hrs)
                notice = f"⏱️ <b>Validity updated to {format_hours_label(cfg['expire_hours'])}!</b>"
            except ValueError:
                await message.reply_text("❌ <b>Invalid hours.</b> Example: <code>/shortener hours 4</code>")
                return
        elif sub in ("set", "site", "url") and len(parts) >= 3:
            new_url, new_key = parse_shortener_site_input(parts[2])
            if not new_url:
                await message.reply_text("❌ <b>Invalid URL/API format.</b>")
                return
            cfg = await db_instance.update_shortener_config(api_url=new_url, api_key=new_key or None)
            notice = f"✅ <b>Shortener updated to <code>{html.escape(new_url)}</code>!</b>"
        elif "." in parts[1]:
            rest = raw.split(maxsplit=1)[1]
            new_url, new_key = parse_shortener_site_input(rest)
            if new_url:
                cfg = await db_instance.update_shortener_config(api_url=new_url, api_key=new_key or None)
                notice = f"✅ <b>Shortener updated to <code>{html.escape(new_url)}</code>!</b>"
            else:
                cfg = await db_instance.get_shortener_config()
        else:
            cfg = await db_instance.get_shortener_config()
    else:
        cfg = await db_instance.get_shortener_config()

    text, kb = render_shortener_admin_panel(cfg, notice=notice)
    await send_ui_message(client, message, text, reply_markup=kb, disable_web_page_preview=True)


@Client.on_message(filters.command(["ui", "uieditor", "setui"]), group=-1)
async def ui_editor_cmd(client, message):
    if not message.from_user or not _is_admin(message.from_user.id):
        return
    text, kb = render_ui_panel()
    await send_ui_message(client, message, text, reply_markup=kb, disable_web_page_preview=True)


# ==========================================
# 5. UTILITY COMMANDS (/id, /legal, /restart)
# ==========================================
@Client.on_message(filters.command(["legal", "disclaimer"]), group=-1)
async def legal_disclaimer(client, message):
    buttons = KM([[KB("🏠 Home", callback_data="home", style="primary"), KB("❌ Close", callback_data="close", style="danger")]])
    await send_ui_message(client, message, msg.LEGAL_DISCLAIMER, reply_markup=buttons, disable_web_page_preview=True)


@Client.on_message(filters.command("id"), group=-1)
async def get_chat_id(client, message):
    chat_id = message.chat.id
    user_id = message.from_user.id if message.from_user else "N/A"
    thread_id = getattr(message, "message_thread_id", None)
    lines = [
        "<blockquote><b>🆔 TELEGRAM IDENTIFIERS</b></blockquote>\n",
        f"<blockquote>👤 <b>User ID:</b> <code>{user_id}</code>",
        f"💬 <b>Chat ID:</b> <code>{chat_id}</code>",
    ]
    if thread_id:
        lines.append(f"🧵 <b>Topic ID:</b> <code>{thread_id}</code>")
    lines[-1] = lines[-1] + "</blockquote>"
    await message.reply_text("\n".join(lines))


@Client.on_message(filters.command("restart"), group=-1)
async def restart_handler(client, message):
    if not message.from_user or not _is_admin(message.from_user.id):
        return
    await message.reply_text("<blockquote><b>🔄 RESTARTING BOT...</b></blockquote>\n<i>Please wait a few seconds.</i>")
    os.execl(sys.executable, sys.executable, *sys.argv)