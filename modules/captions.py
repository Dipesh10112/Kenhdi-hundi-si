"""
modules/captions.py - Telegram Captions, Progress Cards, Banners & Resolution Keyboard
All visual text formatting for Video/PDF/Quiz captions, daily Auto-Upload banners,
live progress cards, and progress bars lives here.
"""
import html
import os
import time
from datetime import datetime

import pytz
from pyrogram.types import InlineKeyboardButton as KB, InlineKeyboardMarkup as KM

from config import Config
from constant import msg
from logger import LOGGER
from modules.thumbnails import _download_image_as_jpeg

DEV_BRAND = "GUTS UPLOADER"
IST = pytz.timezone("Asia/Kolkata")
USER_HANDLE_CACHE: dict[str, tuple[str, str]] = {}


def _make_overall_bar(pct: float, length: int = 12) -> str:
    pct = max(0.0, min(100.0, float(pct)))
    filled = int(round((pct / 100.0) * length))
    return "▰" * filled + "▱" * (length - filled)


def _make_file_bar(pct: float, length: int = 12) -> str:
    pct = max(0.0, min(100.0, float(pct)))
    filled = int(round((pct / 100.0) * length))
    return "█" * filled + "░" * (length - filled)


def _format_duration(seconds: float) -> str:
    sec = max(0, int(seconds))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h:02d}h {m:02dm}m {s:02d}s"
    return f"{m:02d}m {s:02d}s"


def get_resolution_selector_keyboard(course_id, prefix: str = "set_res", include_back: bool = True) -> KM:
    cid = str(course_id)
    rows = [
        [
            KB("🎬 Best (Auto)", callback_data=f"{prefix}:best:{cid}"),
            KB("📺 1080p", callback_data=f"{prefix}:1080:{cid}"),
        ],
        [
            KB("📺 720p", callback_data=f"{prefix}:720:{cid}"),
            KB("📱 480p", callback_data=f"{prefix}:480:{cid}"),
        ],
        [
            KB("📱 360p", callback_data=f"{prefix}:360:{cid}"),
            KB("📱 240p", callback_data=f"{prefix}:240:{cid}"),
        ],
    ]
    if include_back:
        rows.append([KB("🔙 Back", callback_data=f"manage_batch:{cid}")])
    return KM(rows)


def _format_caption_date(raw_ts, converted_ts: str = "") -> str:
    """Format lecture/file timestamp cleanly as YYYY-MM-DD (or N/A)."""
    from datetime import datetime as _dt, timezone as _tz

    val = str(raw_ts or "").strip()
    if val.isdigit():
        try:
            num = int(val)
            dt = _dt.fromtimestamp(num / 1000 if num > 10**12 else num, tz=_tz.utc)
            return dt.strftime("%Y-%m-%d")
        except Exception:
            pass

    for candidate in (val, str(converted_ts or "").strip()):
        if not candidate or candidate.upper() == "N/A":
            continue
        date_part = candidate.split(" ", 1)[0]
        for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%Y/%m/%d", "%d/%m/%Y"):
            try:
                return _dt.strptime(date_part, fmt).strftime("%Y-%m-%d")
            except ValueError:
                continue
    return "N/A"


async def _resolve_user_handle(bot, user_id) -> tuple[str, str]:
    """Resolve (display_handle, profile_url) for embedding inside GUTS UPLOADER link."""
    uid_str = str(user_id or "").strip()
    if uid_str and uid_str in USER_HANDLE_CACHE:
        cached = USER_HANDLE_CACHE[uid_str]
        if isinstance(cached, tuple):
            return cached

    handle = ""
    profile_url = ""
    if uid_str and uid_str.lstrip("-").isdigit():
        try:
            user = await bot.get_users(int(uid_str))
            uname = getattr(user, "username", None)
            fname = getattr(user, "first_name", None)
            if uname:
                clean_u = uname.lstrip("@")
                handle = f"@{clean_u}"
                profile_url = f"https://t.me/{clean_u}"
            elif fname:
                handle = str(fname)
                profile_url = f"tg://user?id={int(uid_str)}"
        except Exception:
            pass

    if not profile_url:
        userlink = str(getattr(Config, "USERLINK", "") or "").strip()
        if userlink:
            profile_url = userlink
            slug = userlink.rstrip("/").rsplit("/", 1)[-1].lstrip("@")
            if slug and "t.me" not in slug.lower() and not handle:
                handle = f"@{slug}"

    if not profile_url and uid_str and uid_str.lstrip("-").isdigit():
        profile_url = f"tg://user?id={int(uid_str)}"

    result = (handle, profile_url)
    if uid_str and (handle or profile_url):
        USER_HANDLE_CACHE[uid_str] = result
    return result


def _build_folder_path(subject_name: str, topic_name: str, chapter_name: str = "", forum_title: str = "") -> str:
    """Build full readable app folder hierarchy (e.g. 'Arithmetic ▸ Percentage ▸ Class PDF')."""
    segments: list[str] = []

    def _add_seg(val: str):
        s = " ".join(str(val or "").split()).strip()
        if not s or s.lower() in ("general", "none", "null", "n/a", "untitled"):
            return
        if not segments or segments[-1].casefold() != s.casefold():
            segments.append(s)

    _add_seg(subject_name)
    raw_trail = str(topic_name or "").strip()
    trail_parts = [p.strip() for p in raw_trail.split("▸") if p.strip()]
    if trail_parts:
        for part in trail_parts:
            _add_seg(part)
    else:
        _add_seg(chapter_name or forum_title)

    if not segments:
        return "General"
    return " ▸ ".join(segments)


def _build_item_title_key(name: str, file_type: str = "video") -> str:
    """Normalize (file_type, item_title) for per-topic duplicate & ID-reorder matching."""
    clean_title = " ".join(str(name or "").split()).strip()
    for ext_suffix in (".pdf", ".mp4", ".mkv", ".html"):
        if clean_title.lower().endswith(ext_suffix):
            clean_title = clean_title[: -len(ext_suffix)].rstrip()
            break
    if not clean_title:
        return ""
    ftype = str(file_type or "video").strip().lower()
    return f"{ftype}:{clean_title.casefold()}"


def _format_item_captions(
    style_key: str,
    name: str,
    course_name: str,
    subjectname: str,
    topicname: str,
    ts_str: str,
    credit: str,
    file_seq_id: int = 1,
    question_count: int = 0,
    raw_ts: str = "",
    user_handle: str | tuple[str, str] = "",
    folder_path: str = "",
) -> tuple[str, str, str]:
    """Build the single fixed default caption format for Video, PDF, and Quiz HTML."""
    file_id_str = f"{max(1, int(file_seq_id or 1)):03d}"
    clean_title = " ".join(str(name or "Untitled").split()).strip()
    for ext_suffix in (".pdf", ".mp4", ".mkv", ".html"):
        if clean_title.lower().endswith(ext_suffix):
            clean_title = clean_title[: -len(ext_suffix)].rstrip()
            break

    clean_topic = " ".join(str(topicname or "General").split()).strip()
    clean_sub = " ".join(str(subjectname or "General").split()).strip()
    clean_folder = " ".join(str(folder_path or clean_topic or clean_sub or "General").split()).strip()
    clean_batch = " ".join(str(course_name or "Batch").split()).strip()
    clean_date = _format_caption_date(raw_ts, ts_str)

    if isinstance(user_handle, tuple):
        handle_text, profile_url = user_handle
    else:
        handle_text, profile_url = str(user_handle or ""), ""
        if not profile_url:
            profile_url = str(getattr(Config, "USERLINK", "") or "").strip()

    uploader = (
        str(credit).strip()
        if credit and str(credit).strip().lower() not in ("", "no", "none", "null")
        else DEV_BRAND
    )
    safe_brand = html.escape(DEV_BRAND)
    safe_uploader = html.escape(uploader[:50])

    if profile_url:
        safe_url = html.escape(profile_url, quote=True)
        uploader_link = f'<a href="{safe_url}">{safe_uploader}</a>'
        brand_link = f'<a href="{safe_url}">{safe_brand}</a>'
    else:
        uploader_link = safe_uploader
        brand_link = safe_brand

    downloaded_by_html = brand_link

    fmt_ctx = {
        "file_id": html.escape(file_id_str),
        "title": html.escape(clean_title[:160]),
        "topic": html.escape(clean_topic[:100]),
        "folder": html.escape(clean_folder[:160]),
        "subject": html.escape(clean_sub[:100]),
        "batch": html.escape(clean_batch[:100]),
        "date": html.escape(clean_date[:40]),
        "uploader": safe_uploader,
        "uploader_link": uploader_link,
        "downloaded_by": downloaded_by_html,
        "quiz_details": f"Interactive HTML Quiz ({int(question_count or 0)} Questions)",
    }

    v_cap = msg.FIXED_VIDEO_CAPTION.format(**fmt_ctx)
    p_cap = msg.FIXED_PDF_CAPTION.format(**fmt_ctx)
    q_cap = msg.FIXED_QUIZ_CAPTION.format(**fmt_ctx)
    return v_cap, p_cap, q_cap


def _format_scheduled_update_banner() -> str:
    """Build the clean IST date banner posted before newly uploaded scheduled classes."""
    now_ist = datetime.now(IST)
    return (
        "🤖 <b>Today's Classes Updated Successfully</b> 📥\n"
        "━━━━━━━━━━━━━━━\n"
        f"📅 {now_ist.strftime('%A, %d %B %Y • %I:%M %p')}"
    )


def _format_no_classes_today_banner() -> str:
    """Build the daily 'No Classes Today!' General-topic banner matching Telegram quote card layout."""
    now_ist = datetime.now(IST)
    date_str = f"{now_ist.strftime('%A')}, {now_ist.day} {now_ist.strftime('%B %Y • %I:%M %p')}"
    return (
        "<blockquote><b>📢 No Classes Today!</b></blockquote>\n\n"
        "Take this time to relax or revise a bit. 🌱 💪✨\n\n"
        "_________________________\n\n"
        f"<blockquote>📅 <i>{date_str}</i></blockquote>"
    )


def _format_scheduled_classes_summary_banner(added_items: list[dict], failed_count: int = 0) -> str:
    """Build the General-topic summary listing only newly uploaded file names after a scheduled scan."""
    now_ist = datetime.now(IST)
    date_str = f"{now_ist.strftime('%A')}, {now_ist.day} {now_ist.strftime('%B %Y • %I:%M %p')}"
    lines = []
    for it in added_items[:35]:
        ftype = str(it.get("type") or "video").lower()
        icon = "📄" if ftype == "pdf" else ("📝" if ftype == "quiz_html" else "🎥")
        fname = html.escape(str(it.get("name") or "Untitled"))
        ftopic = html.escape(str(it.get("topic") or "").strip())
        if ftopic and ftopic.lower() != "general":
            lines.append(f"• {icon} <b>{fname}</b> <i>({ftopic})</i>")
        else:
            lines.append(f"• {icon} <b>{fname}</b>")
    if len(added_items) > 35:
        lines.append(f"<i>...and {len(added_items) - 35} more file(s)</i>")
    if failed_count > 0:
        lines.append(f"\n⚠️ <b>Skipped:</b> {failed_count}")
    body = "\n".join(lines)
    return (
        f"<blockquote><b>📢 Today's New Updates ({len(added_items)})</b></blockquote>\n\n"
        f"{body}\n\n"
        "_________________________\n\n"
        f"<blockquote>📅 <i>{date_str}</i></blockquote>"
    )


async def send_progress_card(
    bot,
    chat_id,
    text: str,
    photo: str | None = None,
    thread_id: int | None = None,
    media_state: dict | None = None,
    cache_dir: str | None = None,
):
    """Send a progress/summary card with batch thumbnail photo when available, else plain text."""
    cid = int(chat_id)
    send_kwargs = {}
    if thread_id and int(thread_id) > 1:
        send_kwargs["message_thread_id"] = int(thread_id)

    clean_photo = str(photo or "").strip()
    if clean_photo.lower() in {"", "no", "none", "null", "off", "__off__", "without"}:
        clean_photo = ""
    elif clean_photo.lower().startswith("tgfile:"):
        clean_photo = clean_photo[7:].strip()

    cached_fid = (media_state or {}).get("photo_file_id")
    candidate = cached_fid or clean_photo

    if candidate:
        try:
            sent = await bot.send_photo(
                chat_id=cid,
                photo=candidate,
                caption=text,
                **send_kwargs,
            )
            if media_state is not None and getattr(sent, "photo", None):
                media_state["photo_file_id"] = sent.photo.file_id
            return sent
        except Exception as pe:
            if not cached_fid and clean_photo.lower().startswith(("http://", "https://")):
                tmp_dir = cache_dir or "downloads"
                os.makedirs(tmp_dir, exist_ok=True)
                local_img = os.path.join(tmp_dir, f"report_thumb_{int(time.time() * 1000)}.jpg")
                try:
                    if await _download_image_as_jpeg(clean_photo, local_img):
                        sent = await bot.send_photo(
                            chat_id=cid,
                            photo=local_img,
                            caption=text,
                            **send_kwargs,
                        )
                        if media_state is not None and getattr(sent, "photo", None):
                            media_state["photo_file_id"] = sent.photo.file_id
                        return sent
                except Exception as lpe:
                    LOGGER.warning(f"Local progress thumbnail upload failed: {lpe}")
                finally:
                    try:
                        if os.path.exists(local_img):
                            os.remove(local_img)
                    except Exception:
                        pass
            LOGGER.warning(f"Progress card send_photo failed, falling back to text: {pe}")

    return await bot.send_message(chat_id=cid, text=text, **send_kwargs)


async def edit_progress_card(msg_obj, text: str):
    """Update either a photo-based progress card (edit_caption) or a text message (edit_text)."""
    if not msg_obj:
        return
    if getattr(msg_obj, "photo", None):
        await msg_obj.edit_caption(text)
    else:
        await msg_obj.edit_text(text)
