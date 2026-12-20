"""
constant/buttom.py - Keyboard button layouts for the bot
Reconstructed from constant/buttom.so analysis
"""
from pyrogram.types import InlineKeyboardButton as KB, InlineKeyboardMarkup as KM
from config import Config


def get_contact_url() -> str:
    """Resolve Contact Admin URL from env Config.USERLINK with sensible fallbacks."""
    userlink = str(getattr(Config, "USERLINK", "") or "").strip()
    if userlink:
        if userlink.startswith(("http://", "https://", "tg://")):
            return userlink
        if userlink.lower().startswith("t.me/"):
            return f"https://{userlink}"
        return f"https://t.me/{userlink.lstrip('@')}"

    admin_username = str(getattr(Config, "ADMIN_USERNAME", "") or "").strip().lstrip("@")
    if admin_username:
        return f"https://t.me/{admin_username}"

    admin_id = getattr(Config, "ADMIN_ID", None) or getattr(Config, "OWNER_ID", None)
    if admin_id and str(admin_id).isdigit():
        return f"tg://user?id={admin_id}"

    return "https://t.me/Telegram"


def get_contact_button(label: str = "💬 Contact Admin") -> KB:
    """Inline button pointing to the configured USERLINK/Contact Admin URL."""
    return KB(label, url=get_contact_url())


def contact():
    """Contact/support keyboard."""
    keyboard = KM([
        [get_contact_button("📞 Contact Admin")],
        [KB("📺 Tutorial", url=Config.TUTORIAL_VIDEO)],
        [KB("🏠 Home", callback_data="home"), KB("❌ Close", callback_data="close")]
    ])
    return keyboard


def help_keyboard():
    """Help menu keyboard."""
    keyboard = KM([
        [KB("📱 Add Batch", callback_data="appxlist")],
        [KB("📊 My Batches", callback_data="show_batch")],
        [KB("⚙️ Manage Batch", callback_data="manage_batch")],
        [KB("🗑️ Delete Batch", callback_data="delete_batch")],
        [get_contact_button("📞 Contact")],
        [KB("🏠 Home", callback_data="home"), KB("❌ Close", callback_data="close")]
    ])
    return keyboard


def home():
    """Home/start screen keyboard."""
    keyboard = KM([
        [KB("📱 Add Batch", callback_data="appxlist")],
        [KB("📊 My Batches", callback_data="show_batch"), KB("⚙️ Manage", callback_data="manage_batch")],
        [KB("🗑️ Delete Batch", callback_data="delete_batch")],
        [KB("📚 Help", callback_data="help"), KB("⚖️ Legal", callback_data="legal")],
        [KB("❌ Close ❌", callback_data="close")]
    ])
    return keyboard


def get_start_menu_keyboard(is_admin: bool = False) -> KM:
    """Role-aware main menu keyboard (Bot Stats & Shortener Settings visible to Admin only)."""
    rows = [
        [KB("📚 Select AppX / ClassX App", callback_data="appxlist")],
        [
            KB("📋 My Batches", callback_data="show_batch_list"),
            KB("❓ Help & Commands", callback_data="help"),
        ],
    ]
    if is_admin:
        rows.append(
            [
                KB("📊 Bot Stats", callback_data="stats"),
                KB("🔐 URL Shortener", callback_data="shortener_cb:panel"),
            ]
        )
    rows.append([KB("⚖️ Legal Disclaimer", callback_data="legal")])
    return KM(rows)


def yt_keyboard(watchurl, downloadurl):
    """YouTube video action keyboard."""
    keyboard = KM([
        [KB("▶️ Watch", url=watchurl)],
        [KB("📥 Download", url=downloadurl)],
        [KB("❌ Close", callback_data="close")]
    ])
    return keyboard
