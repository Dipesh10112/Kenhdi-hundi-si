"""
modules/shortener.py - URL Shortener Integration & Timed Access Verification
Supports vplink.in and standard ?api=<KEY>&url=<DEST>&alias=<ALIAS> JSON shortener APIs.
"""
import html
import secrets
from datetime import datetime, timezone

import aiohttp
import pytz
from pyrogram.types import InlineKeyboardButton as KB, InlineKeyboardMarkup as KM

from config import Config
from constant.buttom import get_contact_button
from logger import LOGGER
from master.database import db_instance

IST = pytz.timezone("Asia/Kolkata")
_BOT_USERNAME_CACHE: str = ""


def format_hours_label(hours: float) -> str:
    """Render hour duration cleanly (e.g. '4 Hours' or '30 Mins')."""
    try:
        h = float(hours)
    except (TypeError, ValueError):
        h = 4.0
    if h >= 1.0:
        return f"{int(h)} Hour{'s' if h != 1 else ''}" if h.is_integer() else f"{h:.1f} Hours"
    mins = max(1, int(round(h * 60)))
    return f"{mins} Min{'s' if mins != 1 else ''}"


def format_ist_datetime(dt: datetime | None) -> str:
    if not dt:
        return "Lifetime ♾️"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(IST).strftime("%d %b %Y, %I:%M %p IST")


async def _get_bot_username(client) -> str:
    global _BOT_USERNAME_CACHE
    if _BOT_USERNAME_CACHE:
        return _BOT_USERNAME_CACHE
    if client:
        me_uname = getattr(getattr(client, "me", None), "username", None)
        if me_uname:
            _BOT_USERNAME_CACHE = str(me_uname).lstrip("@").strip()
            return _BOT_USERNAME_CACHE
        try:
            me = await client.get_me()
            if getattr(me, "username", None):
                _BOT_USERNAME_CACHE = str(me.username).lstrip("@").strip()
                return _BOT_USERNAME_CACHE
        except Exception as ge:
            LOGGER.warning(f"Could not fetch bot username for shortener deep-link: {ge}")
    return ""


async def shorten_url(destination_url: str, api_url: str = "", api_key: str = "") -> str:
    """Shorten destination_url via configured URL shortener API (vplink.in compatible)."""
    dest = str(destination_url or "").strip()
    if not dest:
        return ""

    if not api_url or not api_key:
        cfg = await db_instance.get_shortener_config()
        api_url = api_url or cfg["api_url"]
        api_key = api_key or cfg["api_key"]

    if not api_url or not api_key:
        return ""

    alias = f"leo{secrets.token_hex(4)}"
    attempt_params = [
        {"api": api_key, "url": dest, "alias": alias},
        {"api": api_key, "url": dest},
    ]

    async with aiohttp.ClientSession() as session:
        for params in attempt_params:
            try:
                async with session.get(api_url, params=params, timeout=15) as resp:
                    if resp.status != 200:
                        continue
                    raw_text = (await resp.text()).strip()
                    try:
                        data = await resp.json(content_type=None)
                    except Exception:
                        if raw_text.startswith(("http://", "https://")):
                            return raw_text.splitlines()[0].strip()
                        continue

                    if isinstance(data, dict):
                        for key in ("shortenedUrl", "short_url", "shortlink", "url", "link"):
                            val = data.get(key)
                            if isinstance(val, str) and val.startswith(("http://", "https://")):
                                return val.strip()
                        nested = data.get("data")
                        if isinstance(nested, dict):
                            for key in ("shortenedUrl", "short_url", "shortlink", "url", "link"):
                                val = nested.get(key)
                                if isinstance(val, str) and val.startswith(("http://", "https://")):
                                    return val.strip()
            except Exception as se:
                LOGGER.warning(f"Shortener request failed ({api_url}): {se}")
    return ""


async def build_verification_prompt(
    client,
    user_id: int,
    user_name: str = "User",
    extra_notice: str = "",
) -> tuple[str, KM]:
    """Build the URL-shortener verification message & inline buttons for unauthorized/expired users."""
    cfg = await db_instance.get_shortener_config()
    safe_name = html.escape(str(user_name or "User"))
    uid = int(user_id)

    if not cfg.get("enabled"):
        denied_text = (
            f"🚫 <b>Access Denied!</b>\n\n"
            f"Hello <b>{safe_name}</b> (<code>{uid}</code>),\n"
            f"You are <b>not authorized</b> to use <b>LEO MEDIA DOWNLOADER</b>.\n\n"
            f"📩 <i>Tap the button below to contact the admin and request access (share your User ID: <code>{uid}</code>).</i>\n\n"
            f"🛠 <i>Developer: LEO MEDIA DOWNLOADER</i>"
        )
        return denied_text, KM([[get_contact_button()]])

    bot_username = await _get_bot_username(client)
    hours_lbl = format_hours_label(cfg["expire_hours"])
    token = await db_instance.create_verify_token(uid)
    deep_link = f"https://t.me/{bot_username}?start=verify_{token}" if bot_username else ""
    short_link = await shorten_url(deep_link, api_url=cfg["api_url"], api_key=cfg["api_key"]) if deep_link else ""

    notice_block = f"{extra_notice}\n\n" if extra_notice else ""
    rows = []
    if short_link:
        rows.append([KB(f"🔗 Verify Now ({hours_lbl} Access)", url=short_link)])
        tut = str(getattr(Config, "TUTORIAL_VIDEO", "") or "").strip()
        if tut.startswith(("http://", "https://")):
            rows.append([KB("📺 How to Verify", url=tut)])
        rows.append([get_contact_button()])
        text = (
            f"{notice_block}"
            f"🔐 <b>Verification Required!</b>\n\n"
            f"Hello <b>{safe_name}</b> (<code>{uid}</code>),\n"
            f"Bot use karne ke liye niche diye gaye <b>Verify Now</b> link ko open karke verification complete karein.\n\n"
            f"⏳ <b>Access Validity:</b> <code>{hours_lbl}</code>\n"
            f"🔁 <i>{hours_lbl} complete hone ke baad access expire ho jayega aur aapko dobara verify karna hoga.</i>\n\n"
            f"🛠 <i>Developer: LEO MEDIA DOWNLOADER</i>"
        )
        return text, KM(rows)

    rows.append([KB("🔄 Retry /start", url=f"https://t.me/{bot_username}")]) if bot_username else None
    rows.append([get_contact_button()])
    err_text = (
        f"{notice_block}"
        f"⚠️ <b>Verification Link Generate Nahi Ho Saka!</b>\n\n"
        f"Shortener server abhi respond nahi kar raha hai. Thodi der baad dubara <code>/start</code> bhejein ya Admin se contact karein.\n\n"
        f"🛠 <i>Developer: LEO MEDIA DOWNLOADER</i>"
    )
    return err_text, KM(rows)
