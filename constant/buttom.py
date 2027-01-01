"""
constant/buttom.py - Keyboard button layouts & Telegram Bot API 9.4 color style bridge
Supports native Telegram button colors ('primary', 'success', 'danger') via Bot API
while remaining 100% compatible with Pyrofork 2.3.61 MTProto fallback.
"""
import asyncio
import json
import os
import re
from types import SimpleNamespace
import aiohttp
from pyrogram.errors import MessageNotModified
from pyrogram.types import InlineKeyboardButton as _PyroKB, InlineKeyboardMarkup as KM

from config import Config
from logger import LOGGER

VALID_BUTTON_STYLES = ("primary", "success", "danger")
_BOT_API_SESSIONS: dict[int, aiohttp.ClientSession] = {}
_MEDIA_FILE_ID_CACHE: dict[str, tuple[str, str]] = {}
UI_BUTTON_OVERRIDES: dict[str, dict] = {}


def set_ui_button_overrides(overrides: dict | None):
    """Replace active in-memory button label/style overrides."""
    UI_BUTTON_OVERRIDES.clear()
    if isinstance(overrides, dict):
        for k, v in overrides.items():
            if isinstance(v, dict):
                UI_BUTTON_OVERRIDES[str(k)] = dict(v)


def get_ui_btn(key: str, default_text: str, default_style: str | None = None) -> tuple[str, str | None]:
    """Return effective (label, style) for a UI button key."""
    ov = UI_BUTTON_OVERRIDES.get(key)
    if not isinstance(ov, dict):
        return default_text, default_style
    text = str(ov.get("text") or "").strip() or default_text
    if "style" in ov:
        raw_style = ov.get("style")
        style = raw_style if raw_style in VALID_BUTTON_STYLES else None
    else:
        style = default_style
    return text, style


class KB(_PyroKB):
    """InlineKeyboardButton subclass accepting optional Telegram Bot API `style` ('primary'|'success'|'danger')."""

    def __init__(self, text: str, *args, style: str | None = None, **kwargs):
        super().__init__(text, *args, **kwargs)
        self.style = style if style in VALID_BUTTON_STYLES else None


def serialize_markup_for_bot_api(reply_markup) -> dict | None:
    """Convert an InlineKeyboardMarkup into Telegram Bot API JSON dict including button `style`."""
    if not isinstance(reply_markup, KM):
        return None
    rows = []
    for row in getattr(reply_markup, "inline_keyboard", []) or []:
        out_row = []
        for btn in row:
            item = {"text": str(getattr(btn, "text", ""))}
            cb = getattr(btn, "callback_data", None)
            url = getattr(btn, "url", None)
            web_app = getattr(btn, "web_app", None)
            copy_text = getattr(btn, "copy_text", None)
            switch_q = getattr(btn, "switch_inline_query", None)
            switch_cur = getattr(btn, "switch_inline_query_current_chat", None)
            user_id = getattr(btn, "user_id", None)

            if cb is not None:
                item["callback_data"] = cb.decode("utf-8", errors="ignore") if isinstance(cb, bytes) else str(cb)
            elif url is not None:
                item["url"] = str(url)
            elif web_app is not None:
                item["web_app"] = {"url": str(getattr(web_app, "url", web_app))}
            elif copy_text is not None:
                item["copy_text"] = {"text": str(copy_text)}
            elif switch_q is not None:
                item["switch_inline_query"] = str(switch_q)
            elif switch_cur is not None:
                item["switch_inline_query_current_chat"] = str(switch_cur)
            elif user_id is not None:
                item["url"] = f"tg://user?id={user_id}"

            style = getattr(btn, "style", None)
            if style in VALID_BUTTON_STYLES:
                item["style"] = style
            out_row.append(item)
        if out_row:
            rows.append(out_row)
    return {"inline_keyboard": rows}


def _read_file_bytes(path: str) -> bytes:
    with open(path, "rb") as fh:
        return fh.read()


def has_styled_buttons(reply_markup) -> bool:
    """Return True if any button in reply_markup defines a Telegram Bot API color `style`."""
    if not isinstance(reply_markup, KM):
        return False
    for row in getattr(reply_markup, "inline_keyboard", []) or []:
        for btn in row:
            if getattr(btn, "style", None) in VALID_BUTTON_STYLES:
                return True
    return False


async def _get_bot_api_session() -> aiohttp.ClientSession:
    import asyncio
    loop_id = id(asyncio.get_running_loop())
    sess = _BOT_API_SESSIONS.get(loop_id)
    if sess is None or sess.closed:
        sess = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12, connect=5))
        _BOT_API_SESSIONS[loop_id] = sess
    return sess


async def _call_bot_api(method: str, payload: dict) -> tuple[bool, dict | str]:
    token = str(getattr(Config, "BOT_TOKEN", "") or "").strip()
    if not token:
        return False, "Missing BOT_TOKEN"
    url = f"https://api.telegram.org/bot{token}/{method}"
    try:
        session = await _get_bot_api_session()
        async with session.post(url, json=payload) as resp:
            data = await resp.json(content_type=None)
            if isinstance(data, dict) and data.get("ok"):
                return True, data.get("result") or {}
            desc = str(data.get("description") if isinstance(data, dict) else data)
            return False, desc
    except Exception as e:
        return False, str(e)


async def _call_bot_api_multipart(method: str, form: aiohttp.FormData) -> tuple[bool, dict | str]:
    token = str(getattr(Config, "BOT_TOKEN", "") or "").strip()
    if not token:
        return False, "Missing BOT_TOKEN"
    url = f"https://api.telegram.org/bot{token}/{method}"
    try:
        session = await _get_bot_api_session()
        async with session.post(url, data=form) as resp:
            data = await resp.json(content_type=None)
            if isinstance(data, dict) and data.get("ok"):
                return True, data.get("result") or {}
            desc = str(data.get("description") if isinstance(data, dict) else data)
            return False, desc
    except Exception as e:
        return False, str(e)


def _message_has_media(msg_obj) -> bool:
    """Return True if msg_obj carries a photo/animation/video/document attachment."""
    if not msg_obj:
        return False
    return bool(
        getattr(msg_obj, "is_media", False)
        or getattr(msg_obj, "photo", None)
        or getattr(msg_obj, "animation", None)
        or getattr(msg_obj, "video", None)
        or getattr(msg_obj, "document", None)
    )


def _infer_media_kind(media_source: str, media_type: str = "auto") -> str:
    mt = str(media_type or "auto").strip().lower()
    if mt in ("animation", "gif"):
        return "animation"
    if mt == "photo":
        return "photo"
    src_clean = str(media_source or "").split("?", 1)[0].split("#", 1)[0].lower()
    if src_clean.endswith((".gif", ".mp4")):
        return "animation"
    return "photo"


def _extract_bot_api_file_id(res: dict, kind: str) -> str:
    if not isinstance(res, dict):
        return ""
    if kind == "animation":
        anim = res.get("animation") or res.get("document") or {}
        if isinstance(anim, dict) and anim.get("file_id"):
            return str(anim["file_id"])
    photos = res.get("photo")
    if isinstance(photos, list) and photos:
        best = photos[-1]
        if isinstance(best, dict) and best.get("file_id"):
            return str(best["file_id"])
    return ""


class _BotApiMessageProxy:
    """Lightweight Message-compatible proxy returned when sending/editing colored-button messages via Bot API."""

    def __init__(
        self,
        client,
        chat_id: int,
        message_id: int,
        text: str = "",
        is_media: bool = False,
        media_kind: str | None = None,
    ):
        self._client = client
        self.id = int(message_id)
        self.chat = SimpleNamespace(id=int(chat_id))
        self.text = "" if is_media else text
        self.caption = text if is_media else ""
        self.is_media = bool(is_media)
        self.photo = True if (is_media and media_kind == "photo") else None
        self.animation = True if (is_media and media_kind == "animation") else None
        self.video = None
        self.document = None

    async def edit_text(self, text: str, reply_markup=None, disable_web_page_preview: bool | None = None, **kwargs):
        return await edit_ui_message(
            self._client,
            self,
            text,
            reply_markup=reply_markup,
            disable_web_page_preview=disable_web_page_preview,
        )

    async def reply_text(self, text: str, reply_markup=None, disable_web_page_preview: bool | None = None, **kwargs):
        return await send_ui_message(
            self._client,
            self,
            text,
            reply_markup=reply_markup,
            disable_web_page_preview=disable_web_page_preview,
        )

    async def delete(self, **kwargs):
        if self._client:
            return await self._client.delete_messages(self.chat.id, self.id)
        return False


async def send_ui_media_message(
    client,
    target,
    media: str,
    caption: str = "",
    reply_markup=None,
    media_type: str = "auto",
    message_thread_id: int | None = None,
):
    """Send a Photo or GIF/Animation with optional colored inline buttons (Bot API + Pyrofork fallback)."""
    chat_id = int(target.chat.id) if hasattr(target, "chat") else int(target)
    kind = _infer_media_kind(media, media_type)
    method = "sendAnimation" if kind == "animation" else "sendPhoto"
    field = "animation" if kind == "animation" else "photo"
    plain_len = len(re.sub(r"<[^>]+>", "", str(caption or "")))

    # If caption exceeds Telegram's 1024-char media caption limit, send media alone then full text + buttons
    if plain_len > 1000:
        await send_ui_media_message(
            client,
            chat_id,
            media,
            caption="",
            reply_markup=None,
            media_type=kind,
            message_thread_id=message_thread_id,
        )
        return await send_ui_message(
            client,
            chat_id,
            caption,
            reply_markup=reply_markup,
            disable_web_page_preview=True,
            message_thread_id=message_thread_id,
        )

    is_local = bool(media and os.path.isfile(media))
    cache_key = ""
    if is_local:
        try:
            abs_p = os.path.abspath(media)
            cache_key = f"{abs_p}:{os.path.getmtime(abs_p)}:{kind}"
        except OSError:
            cache_key = os.path.abspath(media)

    cached_entry = _MEDIA_FILE_ID_CACHE.get(cache_key) if cache_key else None
    send_ref = cached_entry[0] if cached_entry else media
    use_multipart = is_local and not cached_entry

    markup_dict = serialize_markup_for_bot_api(reply_markup) if has_styled_buttons(reply_markup) else None

    if has_styled_buttons(reply_markup) or is_local:
        if use_multipart:
            raw_bytes = await asyncio.to_thread(_read_file_bytes, media)
            form = aiohttp.FormData()
            form.add_field("chat_id", str(chat_id))
            if caption:
                form.add_field("caption", caption)
                form.add_field("parse_mode", "HTML")
            if message_thread_id and int(message_thread_id) > 1:
                form.add_field("message_thread_id", str(int(message_thread_id)))
            if markup_dict is not None:
                form.add_field("reply_markup", json.dumps(markup_dict))
            elif isinstance(reply_markup, KM):
                ser = serialize_markup_for_bot_api(reply_markup)
                if ser is not None:
                    form.add_field("reply_markup", json.dumps(ser))
            form.add_field(
                field,
                raw_bytes,
                filename=os.path.basename(media),
                content_type="image/gif" if kind == "animation" else "application/octet-stream",
            )
            ok, res = await _call_bot_api_multipart(method, form)
        else:
            payload: dict = {"chat_id": chat_id, field: send_ref}
            if caption:
                payload["caption"] = caption
                payload["parse_mode"] = "HTML"
            if message_thread_id and int(message_thread_id) > 1:
                payload["message_thread_id"] = int(message_thread_id)
            if markup_dict is not None:
                payload["reply_markup"] = markup_dict
            elif isinstance(reply_markup, KM):
                ser = serialize_markup_for_bot_api(reply_markup)
                if ser is not None:
                    payload["reply_markup"] = ser
            ok, res = await _call_bot_api(method, payload)
            # Retry once with fresh local upload if cached file_id became invalid
            if not ok and cached_entry and is_local:
                _MEDIA_FILE_ID_CACHE.pop(cache_key, None)
                raw_bytes = await asyncio.to_thread(_read_file_bytes, media)
                form = aiohttp.FormData()
                form.add_field("chat_id", str(chat_id))
                if caption:
                    form.add_field("caption", caption)
                    form.add_field("parse_mode", "HTML")
                if message_thread_id and int(message_thread_id) > 1:
                    form.add_field("message_thread_id", str(int(message_thread_id)))
                if markup_dict is not None:
                    form.add_field("reply_markup", json.dumps(markup_dict))
                form.add_field(
                    field,
                    raw_bytes,
                    filename=os.path.basename(media),
                    content_type="image/gif" if kind == "animation" else "application/octet-stream",
                )
                ok, res = await _call_bot_api_multipart(method, form)

        if ok and isinstance(res, dict) and res.get("message_id"):
            fid = _extract_bot_api_file_id(res, kind)
            if cache_key and fid:
                _MEDIA_FILE_ID_CACHE[cache_key] = (fid, kind)
            return _BotApiMessageProxy(
                client,
                chat_id,
                int(res["message_id"]),
                text=caption,
                is_media=True,
                media_kind=kind,
            )
        LOGGER.debug(f"[Styled UI media fallback] {res}")

    # MTProto / Pyrofork fallback
    kwargs: dict = {}
    if caption:
        kwargs["caption"] = caption
    if reply_markup is not None:
        kwargs["reply_markup"] = reply_markup
    if message_thread_id and int(message_thread_id) > 1:
        kwargs["message_thread_id"] = int(message_thread_id)

    if kind == "animation":
        sent = await client.send_animation(chat_id, send_ref, **kwargs)
    else:
        sent = await client.send_photo(chat_id, send_ref, **kwargs)
    if cache_key and sent:
        att = getattr(sent, "animation", None) if kind == "animation" else getattr(sent, "photo", None)
        fid = getattr(att, "file_id", "") if att else ""
        if fid:
            _MEDIA_FILE_ID_CACHE[cache_key] = (fid, kind)
    return sent


async def send_ui_message(
    client,
    target,
    text: str,
    reply_markup=None,
    disable_web_page_preview: bool | None = None,
    message_thread_id: int | None = None,
):
    """Send a message using Bot API when colored buttons (`style`) are present, else Pyrofork."""
    is_msg_obj = hasattr(target, "chat") and hasattr(target, "reply_text")
    chat_id = int(target.chat.id) if hasattr(target, "chat") else int(target)

    if has_styled_buttons(reply_markup):
        payload: dict = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "reply_markup": serialize_markup_for_bot_api(reply_markup),
        }
        if disable_web_page_preview:
            payload["link_preview_options"] = {"is_disabled": True}
        if message_thread_id and int(message_thread_id) > 1:
            payload["message_thread_id"] = int(message_thread_id)

        ok, res = await _call_bot_api("sendMessage", payload)
        if ok and isinstance(res, dict) and res.get("message_id"):
            return _BotApiMessageProxy(client, chat_id, int(res["message_id"]), text=text)
        LOGGER.debug(f"[Styled UI send fallback] {res}")

    kwargs = {}
    if reply_markup is not None:
        kwargs["reply_markup"] = reply_markup
    if disable_web_page_preview is not None:
        kwargs["disable_web_page_preview"] = disable_web_page_preview
    if message_thread_id and int(message_thread_id) > 1:
        kwargs["message_thread_id"] = int(message_thread_id)

    if is_msg_obj and not message_thread_id:
        return await target.reply_text(text, **kwargs)
    return await client.send_message(chat_id, text, **kwargs)


async def edit_ui_message(
    client,
    msg_obj,
    text: str,
    reply_markup=None,
    disable_web_page_preview: bool | None = None,
):
    """Edit a message using Bot API when colored buttons (`style`) are present, else Pyrofork.
    If msg_obj is a media message (e.g. /start GIF/Photo), replace it cleanly with a text message."""
    if not msg_obj:
        return None
    chat_id = int(msg_obj.chat.id)
    msg_id = int(msg_obj.id)

    if _message_has_media(msg_obj):
        try:
            await msg_obj.delete()
        except Exception:
            try:
                if client:
                    await client.delete_messages(chat_id, msg_id)
            except Exception:
                pass
        return await send_ui_message(
            client,
            chat_id,
            text,
            reply_markup=reply_markup,
            disable_web_page_preview=disable_web_page_preview,
        )

    if has_styled_buttons(reply_markup):
        payload: dict = {
            "chat_id": chat_id,
            "message_id": msg_id,
            "text": text,
            "parse_mode": "HTML",
            "reply_markup": serialize_markup_for_bot_api(reply_markup),
        }
        if disable_web_page_preview:
            payload["link_preview_options"] = {"is_disabled": True}

        ok, res = await _call_bot_api("editMessageText", payload)
        if ok:
            return _BotApiMessageProxy(client, chat_id, msg_id, text=text)
        if "message is not modified" in str(res).lower():
            return _BotApiMessageProxy(client, chat_id, msg_id, text=text)
        LOGGER.debug(f"[Styled UI edit fallback] {res}")

    kwargs = {}
    if reply_markup is not None:
        kwargs["reply_markup"] = reply_markup
    if disable_web_page_preview is not None:
        kwargs["disable_web_page_preview"] = disable_web_page_preview

    try:
        if isinstance(msg_obj, _BotApiMessageProxy):
            bot_kwargs = dict(chat_id=chat_id, message_id=msg_id, text=text)
            if reply_markup is not None:
                bot_kwargs["reply_markup"] = reply_markup
            if disable_web_page_preview is not None:
                bot_kwargs["disable_web_page_preview"] = disable_web_page_preview
            return await client.edit_message_text(**bot_kwargs)
        return await msg_obj.edit_text(text, **kwargs)
    except MessageNotModified:
        return msg_obj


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


def get_contact_button(label: str = "💬 Contact Admin", style: str | None = "primary") -> KB:
    """Inline button pointing to the configured USERLINK/Contact Admin URL."""
    btn_text, btn_style = get_ui_btn("contact", label, style)
    return KB(btn_text, url=get_contact_url(), style=btn_style)


def contact():
    """Contact/support keyboard."""
    h_txt, h_st = get_ui_btn("home", "🏠 Home", "primary")
    c_txt, c_st = get_ui_btn("close", "❌ Close", "danger")
    keyboard = KM([
        [get_contact_button("📞 Contact Admin", style="primary")],
        [KB("📺 Tutorial", url=Config.TUTORIAL_VIDEO, style="success")],
        [KB(h_txt, callback_data="home", style=h_st), KB(c_txt, callback_data="close", style=c_st)]
    ])
    return keyboard


def help_keyboard():
    """Help menu keyboard."""
    a_txt, a_st = get_ui_btn("select_app", "📱 Add Batch", "primary")
    b_txt, b_st = get_ui_btn("my_batches", "📊 My Batches", "success")
    h_txt, h_st = get_ui_btn("home", "🏠 Home", "primary")
    c_txt, c_st = get_ui_btn("close", "❌ Close", "danger")
    keyboard = KM([
        [KB(a_txt, callback_data="appxlist", style=a_st)],
        [KB(b_txt, callback_data="show_batch_list", style=b_st)],
        [KB("⚙️ Manage Batch", callback_data="manage_batch")],
        [KB("🗑️ Delete Batch", callback_data="delete_batch", style="danger")],
        [get_contact_button("📞 Contact", style="primary")],
        [KB(h_txt, callback_data="home", style=h_st), KB(c_txt, callback_data="close", style=c_st)]
    ])
    return keyboard


def home():
    """Home/start screen keyboard."""
    c_txt, c_st = get_ui_btn("close", "❌ Close", "danger")
    keyboard = KM([
        [KB("📱 Add Batch", callback_data="appxlist", style="primary")],
        [KB("📊 My Batches", callback_data="show_batch_list", style="success"), KB("⚙️ Manage", callback_data="manage_batch")],
        [KB("🗑️ Delete Batch", callback_data="delete_batch", style="danger")],
        [KB("📚 Help", callback_data="help"), KB("⚖️ Legal", callback_data="legal")],
        [KB(c_txt, callback_data="close", style=c_st)]
    ])
    return keyboard


def get_start_menu_keyboard(is_admin: bool = False) -> KM:
    """Role-aware main menu keyboard (Bot Stats, Shortener & UI Editor visible to Admin only)."""
    sel_txt, sel_st = get_ui_btn("select_app", "📚 Select AppX / ClassX App", "primary")
    cus_txt, cus_st = get_ui_btn("custom_api", "🔗 Direct AppX API Login", "success")
    bat_txt, bat_st = get_ui_btn("my_batches", "📋 My Batches", "success")
    hlp_txt, hlp_st = get_ui_btn("help", "📖 Help & Guide", None)
    leg_txt, leg_st = get_ui_btn("legal", "⚖️ Legal Disclaimer", None)
    rows = [
        [KB(sel_txt, callback_data="appxlist", style=sel_st)],
        [KB(cus_txt, callback_data="appx_custom", style=cus_st)],
        [
            KB(bat_txt, callback_data="show_batch_list", style=bat_st),
            KB(hlp_txt, callback_data="help", style=hlp_st),
        ],
    ]
    if is_admin:
        st_txt, st_st = get_ui_btn("stats", "📊 Bot Stats", "primary")
        sh_txt, sh_st = get_ui_btn("shortener", "🔐 Shortener", "primary")
        ui_txt, ui_st = get_ui_btn("ui_editor", "🎨 UI Editor", "primary")
        rows.append(
            [
                KB(st_txt, callback_data="stats", style=st_st),
                KB(sh_txt, callback_data="shortener_cb:panel", style=sh_st),
            ]
        )
        rows.append([KB(ui_txt, callback_data="ui_cb:panel", style=ui_st)])
    rows.append([KB(leg_txt, callback_data="legal", style=leg_st)])
    return KM(rows)


def yt_keyboard(watchurl, downloadurl):
    """YouTube video action keyboard."""
    w_txt, w_st = get_ui_btn("yt_watch", "▶️ Watch on YouTube", "danger")
    o_txt, o_st = get_ui_btn("yt_open", "📥 Open Direct Link", "primary")
    c_txt, c_st = get_ui_btn("close", "✖️ Close", "danger")
    keyboard = KM([
        [KB(w_txt, url=watchurl, style=w_st)],
        [KB(o_txt, url=downloadurl, style=o_st)],
        [KB(c_txt, callback_data="close", style=c_st)]
    ])
    return keyboard
