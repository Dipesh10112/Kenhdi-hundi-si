"""
modules/ui_editor.py - Admin Live Bot UI Customizer (/ui)
Allows Admins to update all bot messages, media captions, button labels & colors,
branding, watermark, and links directly from Telegram, persisted in MongoDB.
"""
import asyncio
import html
import json
import os
import re
import time

from pyrogram.parser.html import HTML as _PyroHTML

from config import Config
from constant import msg
from constant.buttom import (
    KB,
    KM,
    VALID_BUTTON_STYLES,
    edit_ui_message,
    get_start_menu_keyboard,
    send_ui_media_message,
    send_ui_message,
    set_ui_button_overrides,
)
from listener import ListenerCancelled
from logger import LOGGER
from master.database import db_instance
from modules import captions as _captions_mod
from modules import thumbnails as _thumbnails_mod

# Field specifications: key -> (human_label, category, placeholder_hint, dummy_args_or_dict)
UI_FIELD_SPECS: dict[str, tuple[str, str, str, object]] = {
    "START_MSG": ("Welcome (/start)", "msg", "", None),
    "HELP_MSG": ("Help Guide (/help)", "msg", "", None),
    "LEGAL_DISCLAIMER": ("Legal Disclaimer (/legal)", "msg", "", None),
    "LOGIN_OPTIONS": ("Login Prompt", "msg", "", None),
    "OTP_SENT": ("OTP Sent Prompt", "msg", "", None),
    "LOGIN_SUCCESS": ("Login Success", "msg", "1 positional `{}` = status text", ("Fetching batches...",)),
    "LOGIN_ERROR": ("Login Failed", "msg", "1 positional `{}` = error reason", ("Invalid credentials",)),
    "INVALID_TOKEN": ("Invalid Token Error", "msg", "", None),
    "BATCH_SELECTION": ("Batch Selection Prompt", "msg", "", None),
    "SCHEDULE_TIME": ("Schedule Prompt", "msg", "", None),
    "INVALID_TIME_FORMAT": ("Invalid Time Error", "msg", "", None),
    "CREDIT_OPTIONS": ("Credit Name Prompt", "msg", "", None),
    "THUMBNAIL_OPTIONS": ("Thumbnail Options", "msg", "", None),
    "GROUP_SETUP": ("Target Group Prompt", "msg", "", None),
    "CONFIRM_CONFIG": (
        "Batch Saved Card",
        "msg",
        "7 positional `{}` = App, ID, Batch, Group, Quality, Schedule, Credit",
        ("AppX", "101", "Batch", "-100123", "720p", "21:30", "Leo"),
    ),
    "YT_VIDEO_CAPTION": ("YouTube Lecture Header", "msg", "", None),
    "LAST_BATCH_COMPLETED": (
        "Batch Completed Card",
        "msg",
        "4 positional `{}` = Batch ID, Batch Name, PDFs/Quizzes, Videos",
        ("101", "Batch Name", 10, 25),
    ),
    "FIXED_VIDEO_CAPTION": (
        "Video File Caption",
        "cap",
        "`{file_id}`, `{title}`, `{topic}`, `{folder}`, `{subject}`, `{batch}`, `{date}`, `{uploader}`, `{uploader_link}`, `{downloaded_by}`",
        {
            "file_id": "001",
            "title": "Sample Video",
            "topic": "Algebra",
            "folder": "Maths ▸ Algebra",
            "subject": "Maths",
            "batch": "Foundation",
            "date": "2026-01-01",
            "uploader": "Leo",
            "uploader_link": "Leo",
            "downloaded_by": "Leo",
        },
    ),
    "FIXED_PDF_CAPTION": (
        "PDF File Caption",
        "cap",
        "`{file_id}`, `{title}`, `{topic}`, `{folder}`, `{subject}`, `{batch}`, `{date}`, `{uploader}`, `{uploader_link}`, `{downloaded_by}`",
        {
            "file_id": "001",
            "title": "Sample Notes",
            "topic": "Algebra",
            "folder": "Maths ▸ Algebra",
            "subject": "Maths",
            "batch": "Foundation",
            "date": "2026-01-01",
            "uploader": "Leo",
            "uploader_link": "Leo",
            "downloaded_by": "Leo",
        },
    ),
    "FIXED_QUIZ_CAPTION": (
        "Quiz HTML Caption",
        "cap",
        "`{file_id}`, `{title}`, `{topic}`, `{folder}`, `{subject}`, `{batch}`, `{date}`, `{uploader}`, `{uploader_link}`, `{downloaded_by}`, `{quiz_details}`",
        {
            "file_id": "001",
            "title": "Sample Quiz",
            "topic": "Algebra",
            "folder": "Maths ▸ Algebra",
            "subject": "Maths",
            "batch": "Foundation",
            "date": "2026-01-01",
            "uploader": "Leo",
            "uploader_link": "Leo",
            "downloaded_by": "Leo",
            "quiz_details": "Interactive HTML Quiz (25 Questions)",
        },
    ),
}

UI_BUTTON_SPECS: dict[str, tuple[str, str, str | None]] = {
    "select_app": ("Select App (Home)", "📚 Select AppX / ClassX App", "primary"),
    "my_batches": ("My Batches (Home)", "📋 My Batches", "success"),
    "help": ("Help & Guide (Home)", "📖 Help & Guide", None),
    "stats": ("Bot Stats (Admin)", "📊 Bot Stats", "primary"),
    "shortener": ("Shortener (Admin)", "🔐 Shortener", "primary"),
    "ui_editor": ("UI Editor (Admin)", "🎨 UI Editor", "primary"),
    "legal": ("Legal Disclaimer", "⚖️ Legal Disclaimer", None),
    "contact": ("Contact Admin", "💬 Contact Admin", "primary"),
    "home": ("Home Navigation", "🏠 Home", "primary"),
    "close": ("Close Button", "❌ Close", "danger"),
    "back": ("Back Navigation", "🔙 Back", "primary"),
    "yt_watch": ("YouTube Watch", "▶️ Watch on YouTube", "danger"),
    "yt_open": ("YouTube Direct Link", "📥 Open Direct Link", "primary"),
    "resume": ("Resume Batch", "▶️ Resume", "success"),
    "reupload": ("Full Re-Upload", "♻️ Full Re-Upload", "primary"),
    "stop": ("Stop Batch", "🛑 Stop", "danger"),
    "delete": ("Delete Batch", "🗑️ Delete", "danger"),
    "progress_btn": ("Progress Card Button", "📢 Join Channel", "primary"),
}

UI_BRAND_SPECS: dict[str, str] = {
    "uploader_brand": "Uploader / Progress Card Brand",
    "thumb_watermark": "Video Thumbnail Watermark",
    "contact_url": "Contact Admin Link (USERLINK)",
    "tutorial_url": "Tutorial / How-to-Verify Link",
    "progress_btn_url": "Progress Card Button Link (URL)",
}

# Capture factory defaults once at module load
_DEFAULT_MESSAGES: dict[str, str] = {k: str(getattr(msg, k, "")) for k in UI_FIELD_SPECS}
_DEFAULT_BRAND: dict[str, str] = {
    "uploader_brand": str(_captions_mod.DEV_BRAND),
    "thumb_watermark": str(_thumbnails_mod.THUMB_WATERMARK),
    "contact_url": str(getattr(Config, "USERLINK", "") or ""),
    "tutorial_url": str(getattr(Config, "TUTORIAL_VIDEO", "") or ""),
    "progress_btn_url": str(getattr(_captions_mod, "PROGRESS_BTN_URL", "") or ""),
}

DEFAULT_START_MEDIA = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "assets",
    "start_banner.gif",
)

_ACTIVE_UI_CONFIG: dict = {"messages": {}, "buttons": {}, "brand": {}, "start_media": {}}
_TAG_SCAN_RE = re.compile(r"<(/?)(b|i|u|s|code|pre|blockquote|a)(?:\s+[^>]*)?>", re.I)
_RAW_HTML_CHECK_RE = re.compile(r"<(?:b|i|u|s|code|pre|blockquote|a)\b[^>]*>", re.I)


def _clone_active_cfg() -> dict:
    return {
        "messages": dict(_ACTIVE_UI_CONFIG["messages"]),
        "buttons": dict(_ACTIVE_UI_CONFIG["buttons"]),
        "brand": dict(_ACTIVE_UI_CONFIG["brand"]),
        "start_media": dict(_ACTIVE_UI_CONFIG.get("start_media") or {}),
    }


def _clean_start_media_cfg(raw) -> dict:
    if not isinstance(raw, dict):
        return {}
    src = str(raw.get("source") or "").strip()
    mtype = str(raw.get("type") or "").strip().lower()
    if not src:
        return {}
    if src.lower() == "none" or mtype == "none":
        return {"source": "none", "type": "none"}
    if mtype not in ("animation", "photo"):
        mtype = "animation" if src.split("?", 1)[0].lower().endswith((".gif", ".mp4")) else "photo"
    return {"source": src, "type": mtype}


def get_start_media_config() -> tuple[str | None, str]:
    """Return effective (media_source_or_none, 'animation'|'photo'|'none') for /start."""
    ov = _ACTIVE_UI_CONFIG.get("start_media") or {}
    src = str(ov.get("source") or "").strip()
    mtype = str(ov.get("type") or "").strip().lower()
    if src.lower() == "none" or mtype == "none":
        return None, "none"
    if src:
        return src, (mtype if mtype in ("animation", "photo") else "photo")
    if os.path.isfile(DEFAULT_START_MEDIA):
        return DEFAULT_START_MEDIA, "animation"
    return None, "none"


def _start_media_summary() -> str:
    ov = _ACTIVE_UI_CONFIG.get("start_media") or {}
    src = str(ov.get("source") or "").strip()
    mtype = str(ov.get("type") or "").strip().lower()
    if src.lower() == "none" or mtype == "none":
        return "Disabled (Text Only)"
    if src:
        if src.startswith(("http://", "https://")):
            return f"Custom URL ({mtype.upper()})"
        return f"Custom Telegram {mtype.upper()}"
    if os.path.isfile(DEFAULT_START_MEDIA):
        return "Default GIF (Royal Neon)"
    return "None (Text Only)"


async def send_start_screen(
    client,
    target,
    is_admin: bool = False,
    caption_prefix: str = "",
    replace_msg=None,
):
    """Send the /start screen with configured GIF/Photo banner (or text fallback)."""
    chat_id = int(target.chat.id) if hasattr(target, "chat") else int(target)
    caption = f"{caption_prefix}{msg.START_MSG}" if caption_prefix else msg.START_MSG
    kb = get_start_menu_keyboard(is_admin=is_admin)
    media_src, media_type = get_start_media_config()

    if replace_msg:
        try:
            await replace_msg.delete()
        except Exception:
            try:
                if client and hasattr(replace_msg, "id"):
                    await client.delete_messages(chat_id, int(replace_msg.id))
            except Exception:
                pass

    if media_src:
        try:
            return await send_ui_media_message(
                client,
                chat_id,
                media_src,
                caption=caption,
                reply_markup=kb,
                media_type=media_type,
            )
        except Exception as e:
            LOGGER.warning(f"[Start banner fallback to text] {e}")

    return await send_ui_message(
        client,
        chat_id,
        caption,
        reply_markup=kb,
        disable_web_page_preview=True,
    )


def _style_badge(style: str | None) -> str:
    return {
        "primary": "🔵 Blue",
        "success": "🟢 Green",
        "danger": "🔴 Red",
    }.get(style, "⚪ Default")


def _style_dot(style: str | None) -> str:
    return {
        "primary": "🔵",
        "success": "🟢",
        "danger": "🔴",
    }.get(style, "⚪")


def _normalize_link(raw_val: str) -> str:
    val = str(raw_val or "").strip()
    if not val:
        return ""
    if val.startswith(("http://", "https://", "tg://")):
        return val
    if val.lower().startswith("t.me/"):
        return f"https://{val}"
    if val.startswith("@") and len(val) > 1 and " " not in val:
        return f"https://t.me/{val[1:]}"
    return ""


def _extract_html_input(message_obj) -> str:
    """Extract raw HTML if provided explicitly, else convert Telegram rich-text formatting to HTML."""
    if not message_obj:
        return ""
    text_obj = getattr(message_obj, "text", None) or getattr(message_obj, "caption", None)
    if not text_obj:
        return ""
    raw_plain = str(text_obj)
    if _RAW_HTML_CHECK_RE.search(raw_plain):
        return raw_plain.strip()
    rich_html = getattr(text_obj, "html", None)
    if isinstance(rich_html, str) and rich_html.strip():
        return rich_html.strip()
    return raw_plain.strip()


async def _validate_template_text(field_key: str, candidate: str) -> tuple[bool, str]:
    """Validate Telegram HTML tags, placeholder syntax, and length limits before saving."""
    text = str(candidate or "").strip()
    if not text:
        return False, "Message cannot be empty."
    if len(text) > 3900:
        return False, f"Message is too long ({len(text)} chars; max 3900)."

    # 1. Check HTML tag balance
    stack: list[str] = []
    for m in _TAG_SCAN_RE.finditer(text):
        is_close = m.group(1) == "/"
        tag = m.group(2).lower()
        if not is_close:
            stack.append(tag)
        else:
            if not stack or stack[-1] != tag:
                expected = f"</{stack[-1]}>" if stack else "none"
                return False, f"Mismatched HTML tag `&lt;/{tag}&gt;` (expected `{expected}`)."
            stack.pop()
    if stack:
        return False, f"Unclosed HTML tag: `&lt;{stack[-1]}&gt;`."

    # 2. Validate placeholder formatting
    spec = UI_FIELD_SPECS.get(field_key)
    if spec:
        _, cat, _, dummy = spec
        try:
            if isinstance(dummy, tuple):
                rendered = text.format(*dummy)
            elif isinstance(dummy, dict):
                class _SafeDict(dict):
                    def __missing__(self, k):
                        return ""
                rendered = text.format_map(_SafeDict(dummy))
            else:
                rendered = text
        except Exception as fe:
            return False, f"Invalid placeholder formatting: {html.escape(str(fe))}"

        if cat == "cap" and len(rendered) > 1024:
            return False, f"Caption exceeds Telegram's 1024-character media caption limit ({len(rendered)} chars)."

        try:
            parsed = await _PyroHTML(None).parse(rendered)
            if not parsed or not parsed.get("message"):
                return False, "Rendered HTML produced an empty message."
        except Exception as pe:
            return False, f"Telegram HTML parse failed: {html.escape(str(pe))}"

    return True, ""


def apply_ui_config(cfg: dict | None) -> dict:
    """Apply UI overrides in-memory across constant.msg, buttons, captions, thumbnails, and Config."""
    global _ACTIVE_UI_CONFIG
    cfg = cfg if isinstance(cfg, dict) else {}
    clean_msgs = {
        k: str(v)
        for k, v in (cfg.get("messages") or {}).items()
        if k in UI_FIELD_SPECS and isinstance(v, str) and v.strip()
    }
    clean_btns = {
        k: dict(v)
        for k, v in (cfg.get("buttons") or {}).items()
        if k in UI_BUTTON_SPECS and isinstance(v, dict)
    }
    clean_brand = {
        k: str(v).strip()
        for k, v in (cfg.get("brand") or {}).items()
        if k in UI_BRAND_SPECS and isinstance(v, str) and v.strip()
    }
    clean_start_media = _clean_start_media_cfg(cfg.get("start_media"))

    _ACTIVE_UI_CONFIG = {
        "messages": clean_msgs,
        "buttons": clean_btns,
        "brand": clean_brand,
        "start_media": clean_start_media,
    }

    # 1. Apply message & caption strings onto constant.msg
    for key, default_val in _DEFAULT_MESSAGES.items():
        setattr(msg, key, clean_msgs.get(key, default_val))

    msg.VIDEO_CAPTION_V2 = msg.FIXED_VIDEO_CAPTION
    msg.PDF_CAPTION_V2 = msg.FIXED_PDF_CAPTION
    msg.QUIZ_CAPTION_V2 = msg.FIXED_QUIZ_CAPTION
    msg.CAPTION_STYLES["1"]["video"] = msg.FIXED_VIDEO_CAPTION
    msg.CAPTION_STYLES["1"]["pdf"] = msg.FIXED_PDF_CAPTION
    msg.CAPTION_STYLES["1"]["quiz"] = msg.FIXED_QUIZ_CAPTION

    # 2. Apply buttons
    set_ui_button_overrides(clean_btns)

    # 3. Apply branding & links
    _captions_mod.DEV_BRAND = clean_brand.get("uploader_brand", _DEFAULT_BRAND["uploader_brand"])
    _captions_mod.USER_HANDLE_CACHE.clear()
    pb_def_txt, pb_def_st = UI_BUTTON_SPECS["progress_btn"][1], UI_BUTTON_SPECS["progress_btn"][2]
    pb_ov = clean_btns.get("progress_btn") or {}
    _captions_mod.PROGRESS_BTN_TEXT = str(pb_ov.get("text") or "").strip() or pb_def_txt
    _captions_mod.PROGRESS_BTN_STYLE = pb_ov.get("style", pb_def_st) if "style" in pb_ov else pb_def_st
    _captions_mod.PROGRESS_BTN_URL = clean_brand.get("progress_btn_url", _DEFAULT_BRAND["progress_btn_url"])
    _thumbnails_mod.THUMB_WATERMARK = clean_brand.get("thumb_watermark", _DEFAULT_BRAND["thumb_watermark"])
    Config.USERLINK = clean_brand.get("contact_url", _DEFAULT_BRAND["contact_url"])
    Config.TUTORIAL_VIDEO = clean_brand.get("tutorial_url", _DEFAULT_BRAND["tutorial_url"])
    return _ACTIVE_UI_CONFIG


async def load_and_apply_ui_config() -> dict:
    """Load persisted UI overrides from MongoDB at startup and apply immediately."""
    cfg = await db_instance.get_ui_config()
    applied = apply_ui_config(cfg)
    total = (
        len(applied["messages"])
        + len(applied["buttons"])
        + len(applied["brand"])
        + (1 if applied.get("start_media") else 0)
    )
    if total:
        LOGGER.info(
            f"[UI Config Loaded] messages={len(applied['messages'])} "
            f"buttons={len(applied['buttons'])} brand={len(applied['brand'])} "
            f"start_media={bool(applied.get('start_media'))}"
        )
    return applied


def _build_export_payload() -> dict:
    """Build complete exportable JSON containing current effective UI settings."""
    cur = _ACTIVE_UI_CONFIG
    return {
        "messages": {k: cur["messages"].get(k, _DEFAULT_MESSAGES[k]) for k in UI_FIELD_SPECS},
        "buttons": {
            k: {
                "text": (cur["buttons"].get(k) or {}).get("text") or spec[1],
                "style": (cur["buttons"].get(k) or {}).get("style", spec[2])
                if "style" in (cur["buttons"].get(k) or {})
                else spec[2],
            }
            for k, spec in UI_BUTTON_SPECS.items()
        },
        "brand": {k: cur["brand"].get(k, _DEFAULT_BRAND[k]) for k in UI_BRAND_SPECS},
        "start_media": dict(cur.get("start_media") or {}),
    }


def _render_start_media_panel(notice: str = "") -> tuple[str, KM]:
    ov = _ACTIVE_UI_CONFIG.get("start_media") or {}
    is_custom = bool(ov.get("source"))
    summary = _start_media_summary()
    prefix = f"<blockquote>{notice}</blockquote>\n\n" if notice else ""
    text = (
        f"{prefix}"
        f"<blockquote><b>🖼 /START BANNER / GIF</b>\n"
        f"<i>Change the photo or animated GIF shown on /start</i></blockquote>\n\n"
        f"<blockquote>📌 <b>Active:</b> <code>{html.escape(summary)}</code>\n"
        f"⚙️ <b>Mode:</b> {'🟢 Custom Override' if is_custom else '⚪ Default Bundled GIF'}</blockquote>\n\n"
        f"<i>Upload a Telegram Photo/GIF, paste a direct image/GIF URL, disable it, or reset back to default:</i>"
    )
    rows = [
        [KB("📤 Upload Photo / GIF / URL", callback_data="ui_cb:smedia_set", style="success")],
        [
            KB("🚫 Text Only (Off)", callback_data="ui_cb:smedia_off", style="danger"),
            KB("🔄 Default GIF", callback_data="ui_cb:smedia_rst", style="primary"),
        ],
        [
            KB("👁 Preview /start", callback_data="ui_cb:preview_start"),
            KB("🔙 Back to UI Editor", callback_data="ui_cb:panel", style="primary"),
        ],
    ]
    return text, KM(rows)


def render_ui_panel(notice: str = "") -> tuple[str, KM]:
    """Render main Admin Live UI Customizer dashboard."""
    cur = _ACTIVE_UI_CONFIG
    msg_custom = sum(1 for k in UI_FIELD_SPECS if UI_FIELD_SPECS[k][1] == "msg" and k in cur["messages"])
    cap_custom = sum(1 for k in UI_FIELD_SPECS if UI_FIELD_SPECS[k][1] == "cap" and k in cur["messages"])
    btn_custom = len(cur["buttons"])
    brand_val = html.escape(cur["brand"].get("uploader_brand", _DEFAULT_BRAND["uploader_brand"]))
    wm_val = html.escape(cur["brand"].get("thumb_watermark", _DEFAULT_BRAND["thumb_watermark"]))

    prefix = f"<blockquote>{notice}</blockquote>\n\n" if notice else ""
    text = (
        f"{prefix}"
        f"<blockquote><b>🎨 LIVE BOT UI CUSTOMIZER</b>\n"
        f"<i>Update texts, captions, button labels &amp; colors live inside Telegram</i></blockquote>\n\n"
        f"<blockquote>🏷 <b>Brand:</b> <code>{brand_val}</code>\n"
        f"🖼 <b>Watermark:</b> <code>{wm_val}</code>\n"
        f"🎬 <b>Start Banner:</b> <code>{html.escape(_start_media_summary())}</code>\n"
        f"📝 <b>Custom Messages:</b> <code>{msg_custom}/17</code>\n"
        f"🎬 <b>Custom Captions:</b> <code>{cap_custom}/3</code>\n"
        f"🔘 <b>Custom Buttons:</b> <code>{btn_custom}/{len(UI_BUTTON_SPECS)}</code></blockquote>\n\n"
        f"<i>Choose a category below to edit any screen live:</i>"
    )
    kb = KM(
        [
            [
                KB("📝 Messages", callback_data="ui_cb:cat:msg:0", style="primary"),
                KB("🎬 Captions", callback_data="ui_cb:cat:cap:0", style="primary"),
            ],
            [
                KB("🔘 Buttons & Colors", callback_data="ui_cb:cat:btn:0", style="primary"),
                KB("🏷 Brand & Links", callback_data="ui_cb:cat:brand", style="primary"),
            ],
            [
                KB("🖼 Start Banner / GIF", callback_data="ui_cb:smedia", style="primary"),
                KB("👁 Preview /start", callback_data="ui_cb:preview_start"),
            ],
            [
                KB("📤 Export JSON", callback_data="ui_cb:export", style="success"),
                KB("📥 Import JSON", callback_data="ui_cb:import", style="success"),
            ],
            [KB("♻️ Reset All UI", callback_data="ui_cb:reset_ask", style="danger")],
            [
                KB("🏠 Home", callback_data="home", style="primary"),
                KB("❌ Close", callback_data="close", style="danger"),
            ],
        ]
    )
    return text, kb


def _render_category_list(cat: str, page: int = 0) -> tuple[str, KM]:
    cur = _ACTIVE_UI_CONFIG
    if cat in ("msg", "cap"):
        keys = [k for k, spec in UI_FIELD_SPECS.items() if spec[1] == cat]
        per_page = 8
        total_pages = max(1, (len(keys) + per_page - 1) // per_page)
        page = max(0, min(page, total_pages - 1))
        chunk = keys[page * per_page : (page + 1) * per_page]

        rows = []
        for k in chunk:
            label = UI_FIELD_SPECS[k][0]
            mark = "✅ " if k in cur["messages"] else ""
            rows.append([KB(f"{mark}{label}", callback_data=f"ui_cb:view:{k}", style="success" if k in cur["messages"] else None)])

        if total_pages > 1:
            nav = []
            if page > 0:
                nav.append(KB("⬅️ Prev", callback_data=f"ui_cb:cat:{cat}:{page - 1}", style="primary"))
            nav.append(KB(f"📄 {page + 1}/{total_pages}", callback_data="ui_cb:noop"))
            if page + 1 < total_pages:
                nav.append(KB("Next ➡️", callback_data=f"ui_cb:cat:{cat}:{page + 1}", style="primary"))
            rows.append(nav)

        rows.append([KB("🔙 Back to UI Editor", callback_data="ui_cb:panel", style="primary")])
        title = "📝 MESSAGE TEMPLATES" if cat == "msg" else "🎬 MEDIA CAPTIONS"
        return (
            f"<blockquote><b>{title}</b></blockquote>\n\n"
            f"<i>Tap any item to preview, copy raw HTML, edit, or reset (✅ = customized):</i>",
            KM(rows),
        )

    if cat == "btn":
        keys = list(UI_BUTTON_SPECS.keys())
        per_page = 8
        total_pages = max(1, (len(keys) + per_page - 1) // per_page)
        page = max(0, min(page, total_pages - 1))
        chunk = keys[page * per_page : (page + 1) * per_page]

        rows = []
        for bk in chunk:
            title, def_txt, def_st = UI_BUTTON_SPECS[bk]
            ov = cur["buttons"].get(bk) or {}
            eff_st = ov.get("style", def_st) if "style" in ov else def_st
            dot = _style_dot(eff_st)
            rows.append([KB(f"{dot} {title}", callback_data=f"ui_cb:btn:{bk}")])

        if total_pages > 1:
            nav = []
            if page > 0:
                nav.append(KB("⬅️ Prev", callback_data=f"ui_cb:cat:btn:{page - 1}", style="primary"))
            nav.append(KB(f"📄 {page + 1}/{total_pages}", callback_data="ui_cb:noop"))
            if page + 1 < total_pages:
                nav.append(KB("Next ➡️", callback_data=f"ui_cb:cat:btn:{page + 1}", style="primary"))
            rows.append(nav)

        rows.append([KB("🔙 Back to UI Editor", callback_data="ui_cb:panel", style="primary")])
        return (
            f"<blockquote><b>🔘 BUTTON TEXTS &amp; COLORS</b></blockquote>\n\n"
            f"<i>Tap any button below to rename it or change its Telegram color:</i>",
            KM(rows),
        )

    # cat == "brand"
    rows = []
    lines = ["<blockquote><b>🏷 BRANDING, WATERMARK &amp; LINKS</b></blockquote>\n"]
    for bk, label in UI_BRAND_SPECS.items():
        val = cur["brand"].get(bk, _DEFAULT_BRAND[bk])
        mark = "✅ " if bk in cur["brand"] else ""
        lines.append(f"• <b>{html.escape(label)}:</b> <code>{html.escape(val or 'Not Set')}</code>")
        rows.append([KB(f"{mark}{label}", callback_data=f"ui_cb:brand:{bk}", style="success" if bk in cur["brand"] else None)])
    rows.append([KB("🔙 Back to UI Editor", callback_data="ui_cb:panel", style="primary")])
    return "\n".join(lines), KM(rows)


def _render_field_detail(field_key: str, notice: str = "") -> tuple[str, KM]:
    label, cat, hint, _ = UI_FIELD_SPECS[field_key]
    cur = _ACTIVE_UI_CONFIG
    is_custom = field_key in cur["messages"]
    current_val = getattr(msg, field_key, _DEFAULT_MESSAGES[field_key])
    preview_raw = current_val[:700] + ("..." if len(current_val) > 700 else "")
    prefix = f"<blockquote>{notice}</blockquote>\n\n" if notice else ""
    hint_block = f"\n🧩 <b>Placeholders:</b> {hint}" if hint else ""

    text = (
        f"{prefix}"
        f"<blockquote><b>✏️ {html.escape(label)}</b>\n"
        f"🔑 <code>{field_key}</code> • {'🟢 Custom' if is_custom else '⚪ Default'}{hint_block}</blockquote>\n\n"
        f"<b>Current Raw HTML:</b>\n"
        f"<pre>{html.escape(preview_raw)}</pre>"
    )
    rows = [
        [
            KB("✏️ Edit Text", callback_data=f"ui_cb:edit:{field_key}", style="success"),
            KB("📋 Send Full Raw", callback_data=f"ui_cb:raw:{field_key}", style="primary"),
        ]
    ]
    if is_custom:
        rows.append([KB("🔄 Reset to Default", callback_data=f"ui_cb:rst:{field_key}", style="danger")])
    rows.append([KB("🔙 Back", callback_data=f"ui_cb:cat:{cat}:0", style="primary")])
    return text, KM(rows)


def _render_button_detail(bkey: str, notice: str = "") -> tuple[str, KM]:
    title, def_txt, def_st = UI_BUTTON_SPECS[bkey]
    cur = _ACTIVE_UI_CONFIG
    ov = cur["buttons"].get(bkey) or {}
    eff_txt = str(ov.get("text") or "").strip() or def_txt
    eff_st = ov.get("style", def_st) if "style" in ov else def_st
    is_custom = bkey in cur["buttons"] or (bkey == "progress_btn" and bool(cur["brand"].get("progress_btn_url")))
    prefix = f"<blockquote>{notice}</blockquote>\n\n" if notice else ""
    link_line = ""
    if bkey == "progress_btn":
        eff_url = str(cur["brand"].get("progress_btn_url") or "").strip()
        link_line = (
            f"\n🔗 <b>Link:</b> <code>{html.escape(eff_url)}</code>"
            if eff_url
            else "\n🔗 <b>Link:</b> <i>Not set (button hidden on progress card)</i>"
        )

    text = (
        f"{prefix}"
        f"<blockquote><b>🔘 EDIT BUTTON: {html.escape(title)}</b></blockquote>\n\n"
        f"<blockquote>🏷 <b>Label:</b> <code>{html.escape(eff_txt)}</code>\n"
        f"🎨 <b>Color:</b> {_style_badge(eff_st)}"
        f"{link_line}\n"
        f"📌 <b>Status:</b> {'🟢 Custom' if is_custom else '⚪ Default'}</blockquote>\n\n"
        f"<i>Pick a color below or edit the button label"
        + (" &amp; link:" if bkey == "progress_btn" else ":")
        + f"</i>"
    )
    rows = [
        [
            KB("🔵 Blue" + (" ✓" if eff_st == "primary" else ""), callback_data=f"ui_cb:bcol:{bkey}:primary", style="primary"),
            KB("🟢 Green" + (" ✓" if eff_st == "success" else ""), callback_data=f"ui_cb:bcol:{bkey}:success", style="success"),
        ],
        [
            KB("🔴 Red" + (" ✓" if eff_st == "danger" else ""), callback_data=f"ui_cb:bcol:{bkey}:danger", style="danger"),
            KB("⚪ Default" + (" ✓" if eff_st is None else ""), callback_data=f"ui_cb:bcol:{bkey}:none"),
        ],
        [KB("✏️ Change Button Text", callback_data=f"ui_cb:btxt:{bkey}", style="primary")],
    ]
    if bkey == "progress_btn":
        eff_url = str(cur["brand"].get("progress_btn_url") or "").strip()
        link_row = [KB("🔗 Change Button Link", callback_data="ui_cb:burl:progress_btn", style="success")]
        if eff_url:
            link_row.append(KB("🚫 Hide Button", callback_data="ui_cb:boff:progress_btn", style="danger"))
        rows.append(link_row)
    if is_custom:
        rows.append([KB("🔄 Reset Button", callback_data=f"ui_cb:brst:{bkey}", style="danger")])
    rows.append([KB("🔙 Back to Buttons", callback_data="ui_cb:cat:btn:0", style="primary")])
    return text, KM(rows)


async def _persist_and_apply(new_cfg: dict):
    applied = apply_ui_config(new_cfg)
    await db_instance.save_ui_config(applied)
    return applied


async def handle_ui_callback(client, query):
    """Handle all Admin-only ui_cb:* live UI customization callbacks."""
    if not query.from_user or not db_instance.is_admin(query.from_user.id):
        await query.answer("🚫 Admin Only!", show_alert=True)
        return

    data = str(query.data or "")
    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else "panel"

    if action == "noop":
        await query.answer()
        return

    if action == "panel":
        await query.answer()
        text, kb = render_ui_panel()
        await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
        return

    if action == "cat" and len(parts) >= 3:
        await query.answer()
        cat = parts[2]
        page = int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else 0
        text, kb = _render_category_list(cat, page=page)
        await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
        return

    if action == "view" and len(parts) >= 3 and parts[2] in UI_FIELD_SPECS:
        await query.answer()
        text, kb = _render_field_detail(parts[2])
        await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
        return

    if action == "raw" and len(parts) >= 3 and parts[2] in UI_FIELD_SPECS:
        fk = parts[2]
        await query.answer("📋 Raw template sent below!")
        raw_val = getattr(msg, fk, _DEFAULT_MESSAGES[fk])
        await client.send_message(
            query.message.chat.id,
            f"<b>📋 Copy Raw Template (<code>{fk}</code>):</b>\n<pre>{html.escape(raw_val)}</pre>",
            disable_web_page_preview=True,
        )
        return

    if action == "rst" and len(parts) >= 3 and parts[2] in UI_FIELD_SPECS:
        fk = parts[2]
        new_cfg = _clone_active_cfg()
        new_cfg["messages"].pop(fk, None)
        await _persist_and_apply(new_cfg)
        await query.answer("🔄 Restored to default!")
        text, kb = _render_field_detail(fk, notice=f"🔄 <b>{html.escape(UI_FIELD_SPECS[fk][0])} restored to default!</b>")
        await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
        return

    if action == "edit" and len(parts) >= 3 and parts[2] in UI_FIELD_SPECS:
        fk = parts[2]
        label, _, hint, _ = UI_FIELD_SPECS[fk]
        await query.answer()
        back_kb = KM([[KB("🔙 Cancel", callback_data=f"ui_cb:view:{fk}", style="danger")]])
        hint_line = f"\n🧩 <b>Placeholders:</b> {hint}\n" if hint else "\n"
        await edit_ui_message(
            client,
            query.message,
            f"<blockquote><b>✏️ EDITING: {html.escape(label)}</b></blockquote>\n\n"
            f"Send the new message below.\n"
            f"<blockquote>• You can format directly in Telegram <i>(Bold, Quote, Code, Link)</i> OR paste raw Telegram HTML (<code>&lt;b&gt;</code>, <code>&lt;blockquote&gt;</code>, etc.).{hint_line}"
            f"• Send <code>reset</code> to restore default, or <code>/cancel</code> to abort.</blockquote>",
            reply_markup=back_kb,
            disable_web_page_preview=True,
        )
        try:
            inp = await client.listen(chat_id=query.message.chat.id, timeout=300)
        except (ListenerCancelled, asyncio.TimeoutError):
            text, kb = _render_field_detail(fk, notice="❌ <b>Edit cancelled or timed out.</b>")
            await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
            return

        candidate = _extract_html_input(inp)
        try:
            await inp.delete()
        except Exception:
            pass

        low = candidate.strip().lower()
        if low in {"/cancel", "cancel"}:
            text, kb = _render_field_detail(fk)
            await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
            return

        new_cfg = _clone_active_cfg()
        if low == "reset":
            new_cfg["messages"].pop(fk, None)
            await _persist_and_apply(new_cfg)
            text, kb = _render_field_detail(fk, notice="🔄 <b>Restored to default!</b>")
            await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
            return

        ok, err_msg = await _validate_template_text(fk, candidate)
        if not ok:
            await edit_ui_message(
                client,
                query.message,
                f"<blockquote><b>❌ INVALID TEMPLATE</b></blockquote>\n\n{err_msg}",
                reply_markup=back_kb,
            )
            return

        new_cfg["messages"][fk] = candidate
        await _persist_and_apply(new_cfg)
        text, kb = _render_field_detail(fk, notice="✅ <b>UI updated live!</b>")
        await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
        return

    if action == "btn" and len(parts) >= 3 and parts[2] in UI_BUTTON_SPECS:
        await query.answer()
        text, kb = _render_button_detail(parts[2])
        await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
        return

    if action == "bcol" and len(parts) >= 4 and parts[2] in UI_BUTTON_SPECS:
        bkey, raw_col = parts[2], parts[3]
        new_style = raw_col if raw_col in VALID_BUTTON_STYLES else None
        new_cfg = _clone_active_cfg()
        cur_ov = dict(new_cfg["buttons"].get(bkey) or {})
        cur_ov["style"] = new_style
        new_cfg["buttons"][bkey] = cur_ov
        await _persist_and_apply(new_cfg)
        await query.answer(f"Color: {_style_badge(new_style)}")
        text, kb = _render_button_detail(bkey, notice=f"✅ <b>Button color set to {_style_badge(new_style)}!</b>")
        await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
        return

    if action == "brst" and len(parts) >= 3 and parts[2] in UI_BUTTON_SPECS:
        bkey = parts[2]
        new_cfg = _clone_active_cfg()
        new_cfg["buttons"].pop(bkey, None)
        if bkey == "progress_btn":
            new_cfg["brand"].pop("progress_btn_url", None)
        await _persist_and_apply(new_cfg)
        await query.answer("🔄 Button reset!")
        text, kb = _render_button_detail(bkey, notice="🔄 <b>Button restored to default!</b>")
        await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
        return

    if action == "boff" and len(parts) >= 3 and parts[2] == "progress_btn":
        new_cfg = _clone_active_cfg()
        new_cfg["brand"].pop("progress_btn_url", None)
        await _persist_and_apply(new_cfg)
        await query.answer("🚫 Progress Card button hidden!")
        text, kb = _render_button_detail("progress_btn", notice="🚫 <b>Progress Card button hidden (link cleared).</b>")
        await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
        return

    if action == "burl" and len(parts) >= 3 and parts[2] == "progress_btn":
        await query.answer()
        back_kb = KM([[KB("🔙 Cancel", callback_data="ui_cb:btn:progress_btn", style="danger")]])
        cur_url = str(_ACTIVE_UI_CONFIG["brand"].get("progress_btn_url") or "").strip()
        await edit_ui_message(
            client,
            query.message,
            f"<blockquote><b>🔗 PROGRESS CARD BUTTON LINK</b></blockquote>\n\n"
            f"📌 <b>Current:</b> <code>{html.escape(cur_url or 'Not Set (Hidden)')}</code>\n\n"
            f"Send a valid URL (<code>https://t.me/Channel</code>, <code>https://...</code>, or <code>@username</code>).\n"
            f"Send <code>off</code> to hide the button, or <code>/cancel</code>:",
            reply_markup=back_kb,
        )
        try:
            inp = await client.listen(chat_id=query.message.chat.id, timeout=120)
        except (ListenerCancelled, asyncio.TimeoutError):
            text, kb = _render_button_detail("progress_btn", notice="❌ <b>Cancelled or timed out.</b>")
            await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
            return

        raw_url = str(inp.text or "").strip() if inp else ""
        try:
            await inp.delete()
        except Exception:
            pass
        if raw_url.lower() in {"/cancel", "cancel"}:
            text, kb = _render_button_detail("progress_btn")
            await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
            return

        new_cfg = _clone_active_cfg()
        if raw_url.lower() in {"off", "none", "no", "null", "remove", "clear", "reset"}:
            new_cfg["brand"].pop("progress_btn_url", None)
            await _persist_and_apply(new_cfg)
            text, kb = _render_button_detail("progress_btn", notice="🚫 <b>Progress Card button hidden!</b>")
            await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
            return

        norm_u = _normalize_link(raw_url)
        if not norm_u:
            await edit_ui_message(
                client,
                query.message,
                "<blockquote><b>❌ INVALID URL</b></blockquote>\n<i>Send a valid link (<code>https://...</code>, <code>t.me/...</code>, or <code>@username</code>).</i>",
                reply_markup=back_kb,
            )
            return

        new_cfg["brand"]["progress_btn_url"] = norm_u
        await _persist_and_apply(new_cfg)
        text, kb = _render_button_detail("progress_btn", notice=f"✅ <b>Button link updated!</b>\n<code>{html.escape(norm_u)}</code>")
        await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
        return

    if action == "btxt" and len(parts) >= 3 and parts[2] in UI_BUTTON_SPECS:
        bkey = parts[2]
        title, def_txt, _ = UI_BUTTON_SPECS[bkey]
        await query.answer()
        back_kb = KM([[KB("🔙 Cancel", callback_data=f"ui_cb:btn:{bkey}", style="danger")]])
        await edit_ui_message(
            client,
            query.message,
            f"<blockquote><b>✏️ RENAME BUTTON: {html.escape(title)}</b></blockquote>\n\n"
            f"Send the new button text (max 48 chars, emoji allowed), or <code>/cancel</code>:",
            reply_markup=back_kb,
        )
        try:
            inp = await client.listen(chat_id=query.message.chat.id, timeout=120)
        except (ListenerCancelled, asyncio.TimeoutError):
            text, kb = _render_button_detail(bkey, notice="❌ <b>Cancelled or timed out.</b>")
            await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
            return

        new_label = " ".join(str((inp.text or "")).split()).strip() if inp else ""
        try:
            await inp.delete()
        except Exception:
            pass
        if new_label.lower() in {"/cancel", "cancel"}:
            text, kb = _render_button_detail(bkey)
            await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
            return
        if not new_label or len(new_label) > 48:
            await edit_ui_message(
                client,
                query.message,
                "<blockquote><b>❌ INVALID LABEL</b></blockquote>\n<i>Button text must be 1–48 characters.</i>",
                reply_markup=back_kb,
            )
            return

        new_cfg = _clone_active_cfg()
        cur_ov = dict(new_cfg["buttons"].get(bkey) or {})
        cur_ov["text"] = new_label
        new_cfg["buttons"][bkey] = cur_ov
        await _persist_and_apply(new_cfg)
        text, kb = _render_button_detail(bkey, notice=f"✅ <b>Button renamed to <code>{html.escape(new_label)}</code>!</b>")
        await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
        return

    if action == "brand" and len(parts) >= 3 and parts[2] in UI_BRAND_SPECS:
        bkey = parts[2]
        label = UI_BRAND_SPECS[bkey]
        cur_val = _ACTIVE_UI_CONFIG["brand"].get(bkey, _DEFAULT_BRAND[bkey])
        await query.answer()
        back_kb = KM([[KB("🔙 Cancel", callback_data="ui_cb:cat:brand", style="danger")]])
        await edit_ui_message(
            client,
            query.message,
            f"<blockquote><b>🏷 UPDATE: {html.escape(label)}</b></blockquote>\n\n"
            f"📌 <b>Current:</b> <code>{html.escape(cur_val or 'Not Set')}</code>\n\n"
            f"Send the new value, <code>reset</code> for default, or <code>/cancel</code>:",
            reply_markup=back_kb,
        )
        try:
            inp = await client.listen(chat_id=query.message.chat.id, timeout=180)
        except (ListenerCancelled, asyncio.TimeoutError):
            text, kb = _render_category_list("brand")
            await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
            return

        raw_val = str(inp.text or "").strip() if inp else ""
        try:
            await inp.delete()
        except Exception:
            pass
        if raw_val.lower() in {"/cancel", "cancel"}:
            text, kb = _render_category_list("brand")
            await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
            return

        new_cfg = _clone_active_cfg()
        if raw_val.lower() == "reset" or (bkey == "progress_btn_url" and raw_val.lower() in {"off", "none", "no", "null", "remove", "clear"}):
            new_cfg["brand"].pop(bkey, None)
        else:
            if bkey in ("contact_url", "tutorial_url", "progress_btn_url"):
                norm_u = _normalize_link(raw_val)
                if not norm_u:
                    await edit_ui_message(
                        client,
                        query.message,
                        "<blockquote><b>❌ INVALID URL</b></blockquote>\n<i>Send a valid link (<code>https://...</code>, <code>t.me/...</code>, or <code>@username</code>).</i>",
                        reply_markup=back_kb,
                    )
                    return
                new_cfg["brand"][bkey] = norm_u
            else:
                clean_txt = " ".join(raw_val.split()).strip()[:80]
                if not clean_txt:
                    await edit_ui_message(
                        client,
                        query.message,
                        "<blockquote><b>❌ EMPTY VALUE</b></blockquote>",
                        reply_markup=back_kb,
                    )
                    return
                new_cfg["brand"][bkey] = clean_txt

        await _persist_and_apply(new_cfg)
        text, kb = _render_category_list("brand")
        await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
        return

    if action == "smedia":
        await query.answer()
        text, kb = _render_start_media_panel()
        await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
        return

    if action == "smedia_off":
        new_cfg = _clone_active_cfg()
        new_cfg["start_media"] = {"source": "none", "type": "none"}
        await _persist_and_apply(new_cfg)
        await query.answer("🚫 Start banner disabled (text only)")
        text, kb = _render_start_media_panel(notice="🚫 <b>Start banner disabled — /start will send text only.</b>")
        await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
        return

    if action == "smedia_rst":
        new_cfg = _clone_active_cfg()
        new_cfg["start_media"] = {}
        await _persist_and_apply(new_cfg)
        await query.answer("🔄 Default GIF restored!")
        text, kb = _render_start_media_panel(notice="🔄 <b>Default Royal Neon GIF restored!</b>")
        await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
        return

    if action == "smedia_set":
        await query.answer()
        back_kb = KM([[KB("🔙 Cancel", callback_data="ui_cb:smedia", style="danger")]])
        await edit_ui_message(
            client,
            query.message,
            "<blockquote><b>📤 SET /START BANNER / GIF</b></blockquote>\n\n"
            "Send any of the following below:\n"
            "<blockquote>• 🖼 <b>Photo</b> — Upload any Telegram photo\n"
            "• 🎬 <b>GIF / Animation</b> — Upload an animated GIF\n"
            "• 🔗 <b>Direct Image/GIF URL</b> — <code>https://...jpg / .png / .gif</code>\n"
            "• <code>off</code> — Text-only /start (no banner)\n"
            "• <code>reset</code> — Restore default Royal Neon GIF</blockquote>\n\n"
            "<i>Send <code>/cancel</code> to abort (3m timeout).</i>",
            reply_markup=back_kb,
            disable_web_page_preview=True,
        )
        try:
            inp = await client.listen(chat_id=query.message.chat.id, timeout=180)
        except (ListenerCancelled, asyncio.TimeoutError):
            text, kb = _render_start_media_panel(notice="❌ <b>Update cancelled or timed out.</b>")
            await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
            return

        new_media: dict | None = None
        err_note = ""
        if inp and getattr(inp, "animation", None) and getattr(inp.animation, "file_id", None):
            new_media = {"source": str(inp.animation.file_id), "type": "animation"}
        elif inp and getattr(inp, "photo", None) and getattr(inp.photo, "file_id", None):
            new_media = {"source": str(inp.photo.file_id), "type": "photo"}
        elif inp and getattr(inp, "document", None) and getattr(inp.document, "file_id", None):
            mime = str(getattr(inp.document, "mime_type", "") or "").lower()
            fname = str(getattr(inp.document, "file_name", "") or "").lower()
            if mime == "image/gif" or fname.endswith(".gif"):
                new_media = {"source": str(inp.document.file_id), "type": "animation"}
            elif mime.startswith("image/") or fname.endswith((".jpg", ".jpeg", ".png", ".webp")):
                new_media = {"source": str(inp.document.file_id), "type": "photo"}
            else:
                err_note = "Unsupported document type. Send a Photo, GIF, or image file (.jpg/.png/.webp/.gif)."
        elif inp and getattr(inp, "text", None):
            raw_val = str(inp.text or "").strip()
            low = raw_val.lower()
            if low in {"/cancel", "cancel"}:
                try:
                    await inp.delete()
                except Exception:
                    pass
                text, kb = _render_start_media_panel()
                await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
                return
            if low == "reset":
                new_media = {}
            elif low in {"off", "none", "disable"}:
                new_media = {"source": "none", "type": "none"}
            elif low.startswith(("http://", "https://")) and " " not in raw_val:
                if "chatgpt.com/s/" in low:
                    err_note = "Please send the downloaded image/GIF directly (or a direct .gif/.png/.jpg URL), not a ChatGPT share page link."
                else:
                    inferred = "animation" if low.split("?", 1)[0].endswith((".gif", ".mp4")) else "photo"
                    new_media = {"source": raw_val, "type": inferred}
            else:
                err_note = "Send a Photo, GIF, direct https:// image URL, <code>off</code>, or <code>reset</code>."
        else:
            err_note = "No supported media detected. Send a Photo, GIF, or direct image URL."

        try:
            await inp.delete()
        except Exception:
            pass

        if new_media is None:
            await edit_ui_message(
                client,
                query.message,
                f"<blockquote><b>❌ INVALID BANNER INPUT</b></blockquote>\n\n{err_note}",
                reply_markup=back_kb,
            )
            return

        new_cfg = _clone_active_cfg()
        new_cfg["start_media"] = new_media
        await _persist_and_apply(new_cfg)
        msg_ok = (
            "🔄 <b>Default Royal Neon GIF restored!</b>"
            if not new_media
            else (
                "🚫 <b>Start banner disabled (text only)!</b>"
                if new_media.get("type") == "none"
                else f"✅ <b>Start banner updated ({html.escape(new_media.get('type', 'photo').upper())})!</b>"
            )
        )
        text, kb = _render_start_media_panel(notice=msg_ok)
        await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
        return

    if action == "preview_start":
        await query.answer("👁 Sending live /start preview...")
        await send_start_screen(client, query.message.chat.id, is_admin=True)
        return

    if action == "export":
        await query.answer("📤 Exporting UI JSON...")
        os.makedirs("downloads", exist_ok=True)
        tmp_path = os.path.join("downloads", f"ui_config_{int(time.time() * 1000)}.json")
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(_build_export_payload(), f, ensure_ascii=False, indent=2)
            await client.send_document(
                query.message.chat.id,
                document=tmp_path,
                caption="<blockquote><b>📤 LIVE UI CONFIGURATION BACKUP</b></blockquote>\n<i>Edit and upload back via 📥 Import JSON anytime.</i>",
            )
        finally:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except Exception:
                pass
        return

    if action == "import":
        await query.answer()
        back_kb = KM([[KB("🔙 Cancel", callback_data="ui_cb:panel", style="danger")]])
        await edit_ui_message(
            client,
            query.message,
            "<blockquote><b>📥 IMPORT UI JSON</b></blockquote>\n\n"
            "Upload your exported <code>.json</code> file (or paste JSON directly), or send <code>/cancel</code>:",
            reply_markup=back_kb,
        )
        try:
            inp = await client.listen(chat_id=query.message.chat.id, timeout=240)
        except (ListenerCancelled, asyncio.TimeoutError):
            text, kb = render_ui_panel(notice="❌ <b>Import cancelled or timed out.</b>")
            await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
            return

        raw_json = ""
        dl_path = None
        try:
            if inp and getattr(inp, "document", None):
                dl_path = await inp.download()
                with open(dl_path, "r", encoding="utf-8") as jf:
                    raw_json = jf.read()
            elif inp and inp.text:
                raw_json = inp.text.strip()
        finally:
            try:
                if dl_path and os.path.exists(dl_path):
                    os.remove(dl_path)
            except Exception:
                pass
            try:
                await inp.delete()
            except Exception:
                pass

        if raw_json.lower() in {"/cancel", "cancel"}:
            text, kb = render_ui_panel()
            await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
            return

        try:
            parsed = json.loads(raw_json)
            if not isinstance(parsed, dict):
                raise ValueError("Top-level JSON must be an object.")
        except Exception as je:
            await edit_ui_message(
                client,
                query.message,
                f"<blockquote><b>❌ INVALID JSON</b></blockquote>\n<code>{html.escape(str(je))}</code>",
                reply_markup=back_kb,
            )
            return

        new_cfg = {
            "messages": {},
            "buttons": {},
            "brand": {},
            "start_media": _clean_start_media_cfg(parsed.get("start_media")),
        }
        for fk, val in (parsed.get("messages") or {}).items():
            if fk in UI_FIELD_SPECS and isinstance(val, str) and val.strip() != _DEFAULT_MESSAGES[fk]:
                ok, err = await _validate_template_text(fk, val)
                if not ok:
                    await edit_ui_message(
                        client,
                        query.message,
                        f"<blockquote><b>❌ VALIDATION ERROR ({fk})</b></blockquote>\n{err}",
                        reply_markup=back_kb,
                    )
                    return
                new_cfg["messages"][fk] = val.strip()

        for bk, bval in (parsed.get("buttons") or {}).items():
            if bk in UI_BUTTON_SPECS and isinstance(bval, dict):
                _, def_txt, def_st = UI_BUTTON_SPECS[bk]
                txt = str(bval.get("text") or def_txt).strip()[:48]
                st = bval.get("style")
                st = st if st in VALID_BUTTON_STYLES else None
                if txt != def_txt or st != def_st:
                    new_cfg["buttons"][bk] = {"text": txt, "style": st}

        for brk, brval in (parsed.get("brand") or {}).items():
            if brk in UI_BRAND_SPECS and isinstance(brval, str) and brval.strip() and brval.strip() != _DEFAULT_BRAND[brk]:
                new_cfg["brand"][brk] = brval.strip()

        await _persist_and_apply(new_cfg)
        text, kb = render_ui_panel(notice="✅ <b>Imported &amp; applied full UI config!</b>")
        await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
        return

    if action == "reset_ask":
        await query.answer()
        await edit_ui_message(
            client,
            query.message,
            "<blockquote><b>⚠️ RESET ENTIRE UI TO DEFAULTS?</b></blockquote>\n\n"
            "<i>All custom messages, captions, button labels/colors, and branding overrides will be cleared.</i>",
            reply_markup=KM(
                [
                    [KB("♻️ Yes, Reset All UI", callback_data="ui_cb:reset_yes", style="danger")],
                    [KB("🔙 Cancel", callback_data="ui_cb:panel", style="primary")],
                ]
            ),
        )
        return

    if action == "reset_yes":
        await db_instance.reset_ui_config()
        apply_ui_config({"messages": {}, "buttons": {}, "brand": {}, "start_media": {}})
        await query.answer("♻️ Full UI reset to defaults!")
        text, kb = render_ui_panel(notice="♻️ <b>All UI settings reset to factory defaults!</b>")
        await edit_ui_message(client, query.message, text, reply_markup=kb, disable_web_page_preview=True)
