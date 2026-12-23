"""
modules/shortener.py - URL Shortener Integration & Timed Access Verification
Supports vplink.in and standard ?api=<KEY>&url=<DEST>&alias=<ALIAS> JSON shortener APIs.
"""
import asyncio
import html
import secrets
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

import aiohttp
import pytz

from config import Config
from constant.buttom import KB, KM, edit_ui_message, get_contact_button
from listener import ListenerCancelled
from logger import LOGGER
from master.database import db_instance

IST = pytz.timezone("Asia/Kolkata")
_BOT_USERNAME_CACHE: str = ""
HOUR_PRESETS = (1, 2, 4, 6, 12, 24, 48)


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
            f"<blockquote><b>🚫 ACCESS DENIED</b></blockquote>\n\n"
            f"Hello <b>{safe_name}</b> (<code>{uid}</code>),\n"
            f"You are currently <b>not authorized</b> to use <b>LEO MEDIA DOWNLOADER</b>.\n\n"
            f"<blockquote>📩 Tap <b>Contact Admin</b> below and share your User ID: <code>{uid}</code></blockquote>"
        )
        return denied_text, KM([[get_contact_button()]])

    bot_username = await _get_bot_username(client)
    hours_lbl = format_hours_label(cfg["expire_hours"])
    token = await db_instance.create_verify_token(uid)
    deep_link = f"https://t.me/{bot_username}?start=verify_{token}" if bot_username else ""
    short_link = await shorten_url(deep_link, api_url=cfg["api_url"], api_key=cfg["api_key"]) if deep_link else ""

    notice_block = f"<blockquote>{extra_notice}</blockquote>\n\n" if extra_notice else ""
    rows = []
    if short_link:
        rows.append([KB(f"🔓 Verify Now ({hours_lbl})", url=short_link, style="success")])
        tut = str(getattr(Config, "TUTORIAL_VIDEO", "") or "").strip()
        if tut.startswith(("http://", "https://")):
            rows.append([KB("📺 How to Verify", url=tut, style="primary")])
        rows.append([get_contact_button()])
        text = (
            f"{notice_block}"
            f"<blockquote><b>🔐 VERIFICATION REQUIRED</b></blockquote>\n\n"
            f"Hello <b>{safe_name}</b> (<code>{uid}</code>),\n"
            f"Complete a quick one-step verification to unlock the bot.\n\n"
            f"<blockquote>⏳ <b>Access Pass:</b> <code>{hours_lbl}</code>\n"
            f"🔁 <b>Renewal:</b> Re-verify automatically when the pass expires</blockquote>\n\n"
            f"👇 <i>Tap <b>Verify Now</b> below to continue.</i>"
        )
        return text, KM(rows)

    rows.append([KB("🔄 Retry /start", url=f"https://t.me/{bot_username}", style="primary")]) if bot_username else None
    rows.append([get_contact_button()])
    err_text = (
        f"{notice_block}"
        f"<blockquote><b>⚠️ VERIFICATION UNAVAILABLE</b></blockquote>\n\n"
        f"Shortener server abhi respond nahi kar raha hai.\n"
        f"<i>Thodi der baad <code>/start</code> bhejein ya Admin se contact karein.</i>"
    )
    return err_text, KM(rows)


def normalize_shortener_api_url(raw: str) -> str:
    """Normalize a website/domain/API URL into a clean shortener API endpoint."""
    val = str(raw or "").strip()
    if not val:
        return ""
    if not val.startswith(("http://", "https://")):
        val = f"https://{val.lstrip('/')}"
    parsed = urlparse(val)
    if not parsed.netloc or "." not in parsed.netloc:
        return ""
    path = (parsed.path or "").rstrip("/")
    if not path:
        path = "/api"
    return f"{parsed.scheme}://{parsed.netloc}{path}"


def parse_shortener_site_input(raw_text: str) -> tuple[str, str]:
    """Parse site/API URL + optional API key from full sample API URL, 'site | key', or 'site key'."""
    text = str(raw_text or "").strip()
    if not text:
        return "", ""

    if "|" in text:
        left, right = text.split("|", 1)
        return normalize_shortener_api_url(left), right.strip()

    first_tok = text.split()[0]
    if "?" in first_tok:
        cand = first_tok if first_tok.startswith(("http://", "https://")) else f"https://{first_tok}"
        parsed = urlparse(cand)
        qs = parse_qs(parsed.query)
        api_key = ""
        for k in ("api", "token", "key", "api_key"):
            vals = qs.get(k)
            if vals and vals[0].strip():
                api_key = vals[0].strip()
                break
        api_url = normalize_shortener_api_url(f"{parsed.scheme}://{parsed.netloc}{parsed.path}")
        if api_url:
            return api_url, api_key

    parts = text.split(maxsplit=1)
    api_url = normalize_shortener_api_url(parts[0])
    api_key = parts[1].strip() if len(parts) > 1 else ""
    return api_url, api_key


def render_shortener_admin_panel(cfg: dict, notice: str = "") -> tuple[str, KM]:
    """Build Admin URL Shortener management text & inline buttons (toggle, site change, multiple hours)."""
    enabled = bool(cfg.get("enabled"))
    api_url = str(cfg.get("api_url") or "Not Set")
    key = str(cfg.get("api_key") or "")
    masked = f"{key[:6]}...{key[-4:]}" if len(key) > 10 else ("Set" if key else "Not Set")
    try:
        cur_hrs = float(cfg.get("expire_hours") or 4.0)
    except (TypeError, ValueError):
        cur_hrs = 4.0

    prefix = f"<blockquote>{notice}</blockquote>\n\n" if notice else ""
    text = (
        f"{prefix}"
        f"<blockquote><b>🔐 URL SHORTENER &amp; ACCESS PANEL</b></blockquote>\n\n"
        f"<blockquote>📡 <b>Status:</b> {'🟢 Enabled' if enabled else '🔴 Disabled'}\n"
        f"🌐 <b>API Endpoint:</b> <code>{html.escape(api_url)}</code>\n"
        f"🔑 <b>API Key:</b> <code>{html.escape(masked)}</code>\n"
        f"⏳ <b>Access Pass:</b> <code>{format_hours_label(cur_hrs)}</code></blockquote>\n\n"
        f"<i>Use the controls below to toggle verification, change provider, or set pass duration:</i>"
    )

    toggle_lbl = "🔴 Turn OFF" if enabled else "🟢 Turn ON"
    toggle_style = "danger" if enabled else "success"
    row1 = [
        KB(toggle_lbl, callback_data="shortener_cb:toggle", style=toggle_style),
        KB("🌐 Change Site / API", callback_data="shortener_cb:set_site", style="primary"),
    ]

    def _hr_btn(h: float) -> KB:
        is_cur = abs(cur_hrs - float(h)) < 0.01
        mark = "✅ " if is_cur else ""
        lbl = f"{mark}{int(h)}h" if float(h).is_integer() else f"{mark}{h}h"
        return KB(lbl, callback_data=f"shortener_cb:hrs:{h:g}", style="success" if is_cur else None)

    row2 = [_hr_btn(h) for h in HOUR_PRESETS[:4]]
    row3 = [_hr_btn(h) for h in HOUR_PRESETS[4:]] + [KB("✏️ Custom Hrs", callback_data="shortener_cb:hrs_custom", style="primary")]
    row4 = [KB("🏠 Home", callback_data="home", style="primary"), KB("❌ Close", callback_data="close", style="danger")]
    return text, KM([row1, row2, row3, row4])


async def handle_shortener_callback(client, query):
    """Handle Admin-only shortener_cb:* button actions & interactive prompts."""
    if not query.from_user or not db_instance.is_admin(query.from_user.id):
        await query.answer("🚫 Admin Only!", show_alert=True)
        return

    data = str(query.data or "")
    action = data.split(":", 1)[1] if ":" in data else "panel"
    back_panel_kb = KM([[KB("🔙 Back to Shortener Panel", callback_data="shortener_cb:panel", style="primary")]])

    if action == "panel":
        await query.answer()
        cfg = await db_instance.get_shortener_config()
        text, kb = render_shortener_admin_panel(cfg)
        await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
        return

    if action == "toggle":
        cur = await db_instance.get_shortener_config()
        cfg = await db_instance.update_shortener_config(enabled=not cur.get("enabled"))
        await query.answer(f"Shortener {'ON' if cfg['enabled'] else 'OFF'}")
        text, kb = render_shortener_admin_panel(cfg)
        await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
        return

    if action.startswith("hrs:"):
        raw_h = action.split(":", 1)[1]
        try:
            hrs = float(raw_h)
            if hrs <= 0:
                raise ValueError("must be positive")
        except ValueError:
            await query.answer("❌ Invalid hours", show_alert=True)
            return
        cfg = await db_instance.update_shortener_config(expire_hours=hrs)
        await query.answer(f"✅ Validity: {format_hours_label(cfg['expire_hours'])}")
        text, kb = render_shortener_admin_panel(cfg)
        await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
        return

    if action == "hrs_custom":
        await query.answer()
        await edit_ui_message(
            client,
            query.message,
            "<blockquote><b>⏱️ CUSTOM ACCESS DURATION</b></blockquote>\n\n"
            "Enter the number of hours each verification pass should last:\n"
            "<blockquote>• Examples: <code>0.5</code> (30 mins), <code>3</code>, <code>8</code>, <code>72</code></blockquote>\n\n"
            "<i>Send <code>/cancel</code> to abort.</i>",
            reply_markup=back_panel_kb,
        )
        try:
            inp = await client.listen(chat_id=query.message.chat.id, timeout=120)
        except (ListenerCancelled, asyncio.TimeoutError):
            cfg = await db_instance.get_shortener_config()
            text, kb = render_shortener_admin_panel(cfg, notice="❌ <b>Custom hours prompt cancelled or timed out.</b>")
            await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
            return
        raw_txt = (inp.text or "").strip() if inp else ""
        try:
            await inp.delete()
        except Exception:
            pass
        if raw_txt.lower() in {"/cancel", "cancel"}:
            cfg = await db_instance.get_shortener_config()
            text, kb = render_shortener_admin_panel(cfg)
            await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
            return
        try:
            hrs = float(raw_txt)
            if hrs <= 0 or hrs > 8760:
                raise ValueError("out of range")
        except ValueError:
            await edit_ui_message(
                client,
                query.message,
                "<blockquote><b>❌ INVALID DURATION</b></blockquote>\n\n"
                "Please enter a positive number between <code>0.05</code> and <code>8760</code> (e.g. <code>4</code> or <code>0.5</code>).",
                reply_markup=back_panel_kb,
            )
            return
        cfg = await db_instance.update_shortener_config(expire_hours=hrs)
        text, kb = render_shortener_admin_panel(
            cfg, notice=f"✅ <b>Validity updated to {format_hours_label(cfg['expire_hours'])}!</b>"
        )
        await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
        return

    if action == "set_site":
        await query.answer()
        await edit_ui_message(
            client,
            query.message,
            "<blockquote><b>🌐 UPDATE SHORTENER PROVIDER</b></blockquote>\n\n"
            "Send your new shortener details in any supported format:\n"
            "<blockquote>• <b>Full API URL:</b>\n<code>https://gplinks.co/api?api=YOUR_KEY&amp;url=dest.com</code>\n"
            "• <b>Site + API Key:</b>\n<code>https://shrinkme.io/api | YOUR_KEY</code>\n"
            "• <b>Domain Only</b> <i>(keeps existing key)</i>:\n<code>newsite.in</code></blockquote>\n\n"
            "<i>Send <code>/cancel</code> to abort.</i>",
            reply_markup=back_panel_kb,
            disable_web_page_preview=True,
        )
        try:
            inp = await client.listen(chat_id=query.message.chat.id, timeout=180)
        except (ListenerCancelled, asyncio.TimeoutError):
            cfg = await db_instance.get_shortener_config()
            text, kb = render_shortener_admin_panel(cfg, notice="❌ <b>Website change cancelled or timed out.</b>")
            await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
            return
        raw_txt = (inp.text or "").strip() if inp else ""
        try:
            await inp.delete()
        except Exception:
            pass
        if raw_txt.lower() in {"/cancel", "cancel"}:
            cfg = await db_instance.get_shortener_config()
            text, kb = render_shortener_admin_panel(cfg)
            await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
            return
        new_url, new_key = parse_shortener_site_input(raw_txt)
        if not new_url:
            await edit_ui_message(
                client,
                query.message,
                "<blockquote><b>❌ INVALID URL FORMAT</b></blockquote>\n\n"
                "<i>Send a valid domain or full shortener API URL.</i>",
                reply_markup=back_panel_kb,
            )
            return
        cfg = await db_instance.update_shortener_config(api_url=new_url, api_key=new_key or None)
        text, kb = render_shortener_admin_panel(
            cfg, notice=f"✅ <b>Shortener updated to <code>{html.escape(new_url)}</code>!</b>"
        )
        await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
