"""
modules/tasks.py - Single-File Sequential High-Speed Pipeline (Rate-Limit Safe)
Supports:
- Strict 1-by-1 Sequential Execution (preserves exact Video -> PDF order & avoids 429 rate limits)
- Multi-URL Fallback ('||') Validation & Auto-Refresh Support
- Smart Chapter/Subject Forum Routing ('STRATEGY' -> STRATEGY, Chapters -> PERCENTAGE)
- Multi-PDF + Interactive Quiz (.html) Upload Support
- Complete Batch Wipe Helper (/delbatch)
"""
import asyncio
import html
import inspect
import os
import re
import shutil
import ssl
import time
from datetime import datetime
from urllib.parse import parse_qs, urlparse
import aiohttp
import pytz
from pyrogram.errors import FloodWait
from pyrogram.types import InlineKeyboardMarkup as KM, InlineKeyboardButton as KB
from logger import LOGGER
from config import Config
from master.database import db_instance
from master import helper, logdb
from constant import msg
from modules.manager import create_topic
from modules.apnaex_extractor import (
    stream_batch_apnaex_logic,
    resolve_single_video_url,
    resolve_single_pdf_url,
    fetch_batch_thumbnail,
    RateLimitError,
    GENERIC_CONTAINER_NAMES,
)

DEV_BRAND = "GUTS UPLOADER"
DEFAULT_MAX_RETRIES = 2
IST = pytz.timezone("Asia/Kolkata")

USER_HANDLE_CACHE: dict[str, str] = {}

ACTIVE_BATCHES: dict[str, dict] = {}
STOP_FLAGS: dict[str, bool] = {}
GLOBAL_STOP: bool = False

TOPIC_LOCKS: dict[str, asyncio.Lock] = {}
TOPIC_MEM_CACHE: dict[str, int] = {}
TOPIC_THUMB_LOCKS: dict[str, asyncio.Lock] = {}
TOPIC_THUMB_POSTED: set[str] = set()
TOPIC_HEADER_LOCKS: dict[str, asyncio.Lock] = {}
TOPIC_HEADER_POSTED: set[str] = set()
CHAT_IS_FORUM_CACHE: dict[int, bool] = {}
CHANNEL_LAST_TOPIC: dict[str, str] = {}

ERROR_URL_MARKERS = (
    "error",
    "invalid",
    "not_found",
    "not-found",
    "404",
    "403",
    "500",
    "null",
    "undefined",
    "expired",
    "failed",
)


def is_batch_stopped(course_id) -> bool:
    return GLOBAL_STOP or STOP_FLAGS.get(str(course_id), False)


def request_stop_batch(course_id=None) -> list[str]:
    """Stop a specific batch ID, or ALL running batches, and immediately release ACTIVE_BATCHES lock."""
    global GLOBAL_STOP
    stopped = []
    if course_id:
        key = str(course_id).strip()
        STOP_FLAGS[key] = True
        ACTIVE_BATCHES.pop(key, None)
        stopped.append(key)
        return stopped

    GLOBAL_STOP = True
    all_keys = set(list(STOP_FLAGS.keys()) + list(ACTIVE_BATCHES.keys()))
    for key in all_keys:
        STOP_FLAGS[key] = True
        ACTIVE_BATCHES.pop(key, None)
        stopped.append(key)
    return stopped


async def delete_batch_data(course_id, chat_id=None, bot=None) -> dict:
    """Stop batch, wipe DB records, log cache (msg_logs), target topic cache, & temp folder (preserves Telegram Log Group)."""
    cid = str(course_id).strip()
    request_stop_batch(cid)
    from modules.scheduler import cancel_batch_scheduler
    cancel_batch_scheduler(cid)
    res = await db_instance.delete_batch_completely(cid, chat_id=chat_id)

    target_chat = res.get("chat_id")
    if target_chat:
        for k in [k for k in TOPIC_MEM_CACHE if k.startswith(f"{target_chat}:")]:
            TOPIC_MEM_CACHE.pop(k, None)
        for k in [k for k in TOPIC_THUMB_POSTED if k.startswith(f"{target_chat}:")]:
            TOPIC_THUMB_POSTED.discard(k)
        for k in [k for k in TOPIC_HEADER_POSTED if k.startswith(f"{target_chat}:")]:
            TOPIC_HEADER_POSTED.discard(k)
        CHANNEL_LAST_TOPIC.pop(str(target_chat), None)

    save_dir = os.path.join("downloads", cid)
    try:
        if os.path.exists(save_dir):
            shutil.rmtree(save_dir)
    except Exception:
        pass
    return res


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
        return f"{h:02d}h {m:02d}m {s:02d}s"
    return f"{m:02d}m {s:02d}s"


def _resolve_forum_topic_title(subject_name: str, topic_name: str, chapter_name: str = "") -> str:
    clean_sub = " ".join(str(subject_name or "").split()).strip()
    clean_chap = " ".join(str(chapter_name or "").split()).strip()
    clean_topic = " ".join(str(topic_name or "").split()).split("▸")[0].strip()

    if "strategy" in clean_sub.lower() and clean_sub:
        return clean_sub[:120]

    for candidate in (clean_chap, clean_topic):
        if (
            candidate
            and candidate.lower() not in ("general", "none", "null", "n/a", "untitled")
            and candidate.lower() not in GENERIC_CONTAINER_NAMES
        ):
            return candidate[:120]

    if clean_sub and clean_sub.lower() not in ("general", "none", "null", "n/a"):
        return clean_sub[:120]
    return "General"


def _is_broken_or_error_url(url: str) -> tuple[bool, str]:
    if not url or not isinstance(url, str):
        return True, "Empty URL"

    clean = url.strip()
    # Extract the primary candidate URL before '||' and '*'
    first_url = clean.split("||")[0].strip()
    if not first_url.startswith(("http://", "https://")):
        return True, "URL does not start with http/https"

    base_url = first_url.split("*")[0]
    parsed = urlparse(base_url)
    if not parsed.netloc or "." not in parsed.netloc:
        return True, "Malformed domain in URL"

    lower_path = parsed.path.lower()
    if lower_path in ("", "/", "/null", "/none", "/undefined", "/error"):
        return True, "Empty or placeholder URL path"

    for marker in ERROR_URL_MARKERS:
        if f"/{marker}" in lower_path or lower_path.endswith(marker):
            return True, f"Error marker '{marker}' detected in URL"

    return False, ""


async def _safe_delete_message(message_obj):
    if not message_obj:
        return
    try:
        await message_obj.delete()
    except Exception:
        pass


async def _cleanup_message_list(msg_list: list):
    for m in list(msg_list):
        await _safe_delete_message(m)
    msg_list.clear()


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
    from datetime import datetime, timezone

    val = str(raw_ts or "").strip()
    if val.isdigit():
        try:
            num = int(val)
            dt = datetime.fromtimestamp(num / 1000 if num > 10**12 else num, tz=timezone.utc)
            return dt.strftime("%Y-%m-%d")
        except Exception:
            pass

    for candidate in (val, str(converted_ts or "").strip()):
        if not candidate or candidate.upper() == "N/A":
            continue
        date_part = candidate.split(" ", 1)[0]
        for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%Y/%m/%d", "%d/%m/%Y"):
            try:
                return datetime.strptime(date_part, fmt).strftime("%Y-%m-%d")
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


async def _maybe_await(val):
    if inspect.isawaitable(val):
        return await val
    return val


async def _chat_supports_topics(bot, chat_id) -> bool:
    """Return True if target chat is a Telegram Forum Supergroup, False for Channels / non-forum groups."""
    if not chat_id:
        return False
    try:
        cid = int(chat_id)
    except (TypeError, ValueError):
        return False
    if cid in CHAT_IS_FORUM_CACHE:
        return CHAT_IS_FORUM_CACHE[cid]
    try:
        chat = await bot.get_chat(cid)
        is_forum = bool(getattr(chat, "is_forum", False))
        CHAT_IS_FORUM_CACHE[cid] = is_forum
        return is_forum
    except Exception:
        return False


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


async def _ensure_topic_header_text(
    bot,
    chat_id,
    course_name: str,
    forum_title: str,
    subject_name: str = "",
    forum_id: int | None = None,
    course_id="",
    scheduled: bool = False,
    scheduled_posted_keys: set[str] | None = None,
) -> None:
    """Post topic header (or Today's Classes Updated banner when scheduled=True) before new topic content."""
    if not chat_id:
        return
    try:
        cid = int(chat_id)
    except (TypeError, ValueError):
        return

    clean_topic = " ".join(str(forum_title or "General").split()).strip()
    clean_batch = " ".join(str(course_name or "Batch").split()).strip()
    clean_sub = " ".join(str(subject_name or "").split()).strip()

    if scheduled:
        target_thread = int(forum_id) if (forum_id and int(forum_id) > 1) else None
        banner_key = f"{cid}:{target_thread}" if target_thread else f"{cid}:channel:{course_id}"
        posted_set = scheduled_posted_keys if scheduled_posted_keys is not None else set()
        if banner_key in posted_set:
            return
        lock = TOPIC_HEADER_LOCKS.setdefault(f"sched:{banner_key}", asyncio.Lock())
        async with lock:
            if banner_key in posted_set:
                return
            kwargs = dict(chat_id=cid, text=_format_scheduled_update_banner())
            if target_thread:
                kwargs["message_thread_id"] = target_thread
            try:
                await bot.send_message(**kwargs)
                posted_set.add(banner_key)
            except Exception as he:
                LOGGER.warning(f"Could not post scheduled update banner for '{clean_topic}': {he}")
        return

    if forum_id and int(forum_id) > 1:
        cache_key = f"{cid}:{int(forum_id)}"
        if cache_key in TOPIC_HEADER_POSTED:
            return
        lock = TOPIC_HEADER_LOCKS.setdefault(cache_key, asyncio.Lock())
        async with lock:
            if cache_key in TOPIC_HEADER_POSTED:
                return
            lines = [
                f"📚 <b>Batch:</b> {html.escape(clean_batch)}",
                f"📂 <b>Topic:</b> {html.escape(clean_topic)}",
            ]
            if clean_sub and clean_sub.lower() not in ("general", clean_topic.lower()):
                lines.append(f"📖 <b>Subject:</b> {html.escape(clean_sub)}")
            try:
                await bot.send_message(
                    chat_id=cid,
                    text="\n".join(lines),
                    message_thread_id=int(forum_id),
                )
                TOPIC_HEADER_POSTED.add(cache_key)
            except Exception as he:
                LOGGER.warning(f"Could not post forum topic header for '{clean_topic}': {he}")
    else:
        channel_key = f"{cid}:{course_id}"
        norm_topic = clean_topic.lower()
        lock = TOPIC_HEADER_LOCKS.setdefault(channel_key, asyncio.Lock())
        async with lock:
            if CHANNEL_LAST_TOPIC.get(channel_key) == norm_topic:
                return
            lines = [
                f"📚 <b>Batch:</b> {html.escape(clean_batch)}",
                f"📂 <b>Topic:</b> {html.escape(clean_topic)}",
            ]
            if clean_sub and clean_sub.lower() not in ("general", clean_topic.lower()):
                lines.append(f"📖 <b>Subject:</b> {html.escape(clean_sub)}")
            try:
                await bot.send_message(chat_id=cid, text="\n".join(lines))
                CHANNEL_LAST_TOPIC[channel_key] = norm_topic
            except Exception as he:
                LOGGER.warning(f"Could not post channel topic header for '{clean_topic}': {he}")


async def _get_or_create_forum_topic(bot, chat_id, topic_title: str) -> int | None:
    if not chat_id:
        return None
    cid = int(chat_id)
    clean_title = " ".join(str(topic_title or "General").split())[:120]
    cache_key = f"{cid}:{clean_title.lower()}"

    if cache_key in TOPIC_MEM_CACHE:
        return TOPIC_MEM_CACHE[cache_key]

    lock = TOPIC_LOCKS.setdefault(cache_key, asyncio.Lock())
    async with lock:
        if cache_key in TOPIC_MEM_CACHE:
            return TOPIC_MEM_CACHE[cache_key]

        existing_id = await db_instance.get_topic(cid, clean_title)
        if not existing_id:
            existing_id = await db_instance.get_topic(str(cid), clean_title)

        if existing_id and int(existing_id) > 1:
            tid = int(existing_id)
            TOPIC_MEM_CACHE[cache_key] = tid
            TOPIC_THUMB_POSTED.add(f"{cid}:{tid}")
            TOPIC_HEADER_POSTED.add(f"{cid}:{tid}")
            return tid

        for attempt in range(1, 4):
            try:
                created_id = await create_topic(bot, cid, clean_title)
                if created_id and int(created_id) > 1:
                    tid = int(created_id)
                    TOPIC_MEM_CACHE[cache_key] = tid
                    await db_instance.save_topic(cid, clean_title, tid)
                    LOGGER.info(f"[Forum Topic Created] '{clean_title}' -> thread_id={tid}")
                    return tid
            except FloodWait as fw:
                wait_s = int(getattr(fw, "value", 5)) + 1
                LOGGER.warning(f"FloodWait creating topic '{clean_title}', sleeping {wait_s}s...")
                await asyncio.sleep(wait_s)
            except Exception as e:
                LOGGER.error(f"Attempt {attempt} failed creating topic '{clean_title}': {e}")
                await asyncio.sleep(2)

    return None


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
                    if await helper._download_image_as_jpeg(clean_photo, local_img):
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


async def _ensure_topic_thumbnail(bot, chat_id, forum_id, thumb, course_name, course_id) -> bool:
    """Post and pin the batch thumbnail once in every chapter topic."""
    clean_thumb = str(thumb or "").strip()
    if clean_thumb.lower() in {"", "no", "none", "null", "off", "__off__", "without"}:
        LOGGER.warning(
            f"[Topic Thumbnail Skipped] Batch={course_id} | Topic={forum_id} | No thumbnail configured"
        )
        return False
    if clean_thumb.lower().startswith("tgfile:"):
        clean_thumb = clean_thumb[7:].strip()
        if not clean_thumb:
            return False

    try:
        cid = int(chat_id)
        tid = int(forum_id)
    except (TypeError, ValueError):
        LOGGER.error(f"[Topic Thumbnail Failed] Invalid chat/topic ID: {chat_id}/{forum_id}")
        return False

    cache_key = f"{cid}:{tid}"
    if cache_key in TOPIC_THUMB_POSTED:
        return True

    lock = TOPIC_THUMB_LOCKS.setdefault(cache_key, asyncio.Lock())
    async with lock:
        if cache_key in TOPIC_THUMB_POSTED:
            return True
        caption = (
            f"📚 <b>{html.escape(str(course_name or 'Batch'))}</b>\n"
            f"🆔 <code>{html.escape(str(course_id))}</code>"
        )
        try:
            photo_message = None
            try:
                photo_message = await bot.send_photo(
                    chat_id=cid,
                    photo=clean_thumb,
                    caption=caption,
                    message_thread_id=tid,
                )
            except Exception:
                if clean_thumb.lower().startswith(("http://", "https://")):
                    os.makedirs("downloads", exist_ok=True)
                    local_img = os.path.join("downloads", f"topic_thumb_{int(time.time() * 1000)}.jpg")
                    try:
                        if await helper._download_image_as_jpeg(clean_thumb, local_img):
                            photo_message = await bot.send_photo(
                                chat_id=cid,
                                photo=local_img,
                                caption=caption,
                                message_thread_id=tid,
                            )
                    finally:
                        try:
                            if os.path.exists(local_img):
                                os.remove(local_img)
                        except Exception:
                            pass
                if not photo_message:
                    raise

            try:
                await photo_message.pin(disable_notification=True)
            except Exception as pin_error:
                LOGGER.error(
                    f"[Topic Thumbnail Pin Failed] Batch={course_id} | Topic={tid} | {pin_error}"
                )
                return False

            TOPIC_THUMB_POSTED.add(cache_key)
            LOGGER.info(
                f"[Topic Thumbnail Pinned] Batch={course_id} | Group={cid} | Topic={tid} | Message={photo_message.id}"
            )
            return True
        except Exception as send_error:
            LOGGER.error(
                f"[Topic Thumbnail Upload Failed] Batch={course_id} | Group={cid} | Topic={tid} | {send_error}"
            )
            return False


async def _get_or_create_log_batch_topic(bot, course_name: str, course_id) -> int | None:
    """Create or reuse a Batch-Name-wise Forum Topic inside LOG_GROUP_ID."""
    log_chat = getattr(Config, "LOG_GROUP_ID", None) or getattr(Config, "LOG_CHANNEL", None)
    if not log_chat:
        return None
    clean_name = " ".join(str(course_name or "").split()).strip()
    if not clean_name or clean_name.lower() == "unknown":
        topic_title = f"Batch {course_id}"[:120]
    elif str(course_id) in clean_name:
        topic_title = clean_name[:120]
    else:
        topic_title = f"{clean_name[:100]} [{course_id}]"
    return await _get_or_create_forum_topic(bot, log_chat, topic_title)


async def _copy_to_log_group(bot, prog, primary_url: str, log_forum_id: int | None = None, course_id=None):
    """Copy uploaded document/media to LOG_CHANNEL inside the batch's forum topic."""
    log_chat = getattr(Config, "LOG_GROUP_ID", None) or getattr(Config, "LOG_CHANNEL", None)
    if not log_chat:
        await db_instance.save_msg_id(primary_url, prog.id, course_id=course_id)
        return
    try:
        copy_kwargs = {}
        if log_forum_id and int(log_forum_id) > 1:
            copy_kwargs["message_thread_id"] = int(log_forum_id)
        log_msg = await prog.copy(int(log_chat), **copy_kwargs)
        if log_msg:
            await db_instance.save_msg_id(primary_url, log_msg.id, course_id=course_id)
    except Exception:
        if log_forum_id:
            try:
                log_msg = await prog.copy(int(log_chat))
                if log_msg:
                    await db_instance.save_msg_id(primary_url, log_msg.id, course_id=course_id)
            except Exception:
                pass


async def _notify_failed_file(
    bot,
    course_id,
    name,
    reason="Invalid / Empty URL",
    url_preview="",
    silent_on_reupload: bool = False,
    log_forum_id: int | None = None,
):
    if silent_on_reupload:
        LOGGER.info(f"[Reupload Filtered Broken Link] Batch={course_id} | {name} | {reason}")
        return

    safe_name = html.escape(str(name)[:60])
    safe_reason = html.escape(str(reason)[:150])
    primary_preview = str(url_preview).split("||")[0] if url_preview else "N/A"
    safe_url = html.escape(primary_preview[:85])

    alert_text = (
        f"⚠️ <b>File Skipped (After Auto-Retry)</b>\n"
        f"🆔 <b>Batch ID:</b> <code>{course_id}</code>\n"
        f"📄 <b>File:</b> <code>{safe_name}</code>\n"
        f"❌ <b>Reason:</b> {safe_reason}\n"
        f"🔗 <b>URL:</b> <code>{safe_url}</code>"
    )
    LOGGER.warning(f"[Skipped] Batch={course_id} | {name} | {reason} | URL={primary_preview[:85]}")
    try:
        log_chat = getattr(Config, "LOG_GROUP_ID", None) or getattr(Config, "LOG_CHANNEL", None)
        if log_chat:
            send_kwargs = {}
            if log_forum_id and int(log_forum_id) > 1:
                send_kwargs["message_thread_id"] = int(log_forum_id)
            await bot.send_message(int(log_chat), alert_text, **send_kwargs)
    except Exception:
        pass


def _is_signed_url_expired(url: str) -> bool:
    """Return True if a CDN signed URL carries an Expires timestamp that has elapsed."""
    try:
        qs = parse_qs(urlparse(str(url or "")).query)
        for key in ("Expires", "expires", "X-Amz-Expires"):
            vals = qs.get(key)
            if vals and str(vals[0]).strip().isdigit():
                exp_ts = int(str(vals[0]).strip())
                if exp_ts > 1_000_000_000 and time.time() >= (exp_ts - 10):
                    return True
    except Exception:
        pass
    return False


def _build_pdf_header_profiles(url_data: dict) -> list[dict]:
    """Build ordered header profiles (derived web host -> clean mobile/browser -> web.classx -> app API)."""
    api_base = str(url_data.get("api_base") or "").strip()
    token = str(url_data.get("token") or "").strip()
    userid = str(url_data.get("userid") or "").strip()
    cookie = str(url_data.get("cookie") or "").strip()
    ua_chrome = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )

    profiles: list[dict] = []
    seen_refs: set[str] = set()

    def _add_web(origin_url: str):
        origin_clean = origin_url.rstrip("/")
        if not origin_clean or origin_clean in seen_refs:
            return
        seen_refs.add(origin_clean)
        h = {
            "User-Agent": ua_chrome,
            "Accept": "application/pdf,application/octet-stream,*/*",
            "Accept-Encoding": "identity",
            "Referer": f"{origin_clean}/",
            "Origin": origin_clean,
        }
        if cookie:
            h["Cookie"] = cookie
        profiles.append(h)

    if api_base:
        parsed_api = urlparse(api_base if api_base.startswith("http") else f"https://{api_base}")
        if parsed_api.netloc:
            host = parsed_api.netloc
            if "api." in host:
                web_host = re.sub(r"api(?=\.)", "", host, count=1)
                _add_web(f"https://{web_host}")
            _add_web(f"https://{host}")

    # Clean mobile/browser profiles (no Authorization/Referer — works for GCS/S3 signed URLs)
    clean_mobile = {
        "User-Agent": "okhttp/4.9.1",
        "Accept": "application/pdf,application/octet-stream,*/*",
        "Accept-Encoding": "identity",
    }
    if cookie:
        clean_mobile["Cookie"] = cookie
    profiles.append(clean_mobile)

    clean_browser = {
        "User-Agent": ua_chrome,
        "Accept": "application/pdf,application/octet-stream,*/*",
        "Accept-Encoding": "identity",
    }
    if cookie:
        clean_browser["Cookie"] = cookie
    profiles.append(clean_browser)

    _add_web("https://web.classx.co.in")

    app_headers = {
        "User-Agent": "okhttp/4.9.1",
        "Accept": "application/pdf,application/octet-stream,*/*",
        "Accept-Encoding": "identity",
        "Client-Service": "Appx",
        "Auth-Key": "appxapi",
        "source": "website",
    }
    if token:
        app_headers["Authorization"] = token
    if userid:
        app_headers["User-ID"] = userid
    if api_base:
        app_headers["Referer"] = f"{api_base.rstrip('/')}/"
        app_headers["Origin"] = api_base.rstrip("/")
    if cookie:
        app_headers["Cookie"] = cookie
    profiles.append(app_headers)

    return profiles


def _download_pdf_cloudscraper_sync(url: str, pdf_path: str, headers_list: list[dict]) -> tuple[bool, str]:
    """Synchronous cloudscraper fallback for Cloudflare-protected PDF CDN URLs."""
    try:
        import cloudscraper
        scraper = cloudscraper.create_scraper(browser={"browser": "chrome", "platform": "windows", "mobile": False})
        is_cs = True
    except Exception:
        import requests
        scraper = requests.Session()
        is_cs = False

    # Build clean attempts: default cloudscraper headers first, then Referer/Cookie variants without overwriting UA
    attempts: list[dict] = [{}]
    seen_refs: set[str] = set()
    for h in headers_list:
        ref = h.get("Referer", "")
        cookie = h.get("Cookie", "")
        if ref and ref not in seen_refs:
            seen_refs.add(ref)
            d = {"Referer": ref}
            if cookie:
                d["Cookie"] = cookie
            attempts.append(d)

    last_err = "Unknown PDF error"
    for hdr in attempts:
        try:
            req_kwargs = dict(headers=hdr or None, stream=True, timeout=(20, 120), allow_redirects=True)
            if not is_cs:
                req_kwargs["verify"] = False
            with scraper.get(url, **req_kwargs) as resp:
                if resp.status_code == 429:
                    return False, "HTTP 429 Too Many Requests from PDF server"
                if resp.status_code != 200:
                    snippet = ""
                    try:
                        snippet = resp.text[:120].replace("\n", " ").strip()
                    except Exception:
                        pass
                    last_err = f"HTTP {resp.status_code} from PDF server" + (f" ({snippet})" if snippet else "")
                    continue
                ct = (resp.headers.get("Content-Type") or "").lower()
                if "text/html" in ct:
                    last_err = "Server returned HTML instead of PDF"
                    continue
                written = 0
                with open(pdf_path, "wb") as f:
                    for chunk in resp.iter_content(chunk_size=1048576):
                        if chunk:
                            f.write(chunk)
                            written += len(chunk)
                if written > 0:
                    return True, ""
                last_err = "Downloaded 0 bytes (empty file)"
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
    return False, last_err


async def _download_pdf_with_headers(url: str, pdf_path: str, url_data: dict, progress_cb=None) -> tuple[bool, str]:
    os.makedirs(os.path.dirname(pdf_path), exist_ok=True)
    header_profiles = _build_pdf_header_profiles(url_data)

    ssl_ctx = ssl.create_default_context()
    ssl_ctx.check_hostname = False
    ssl_ctx.verify_mode = ssl.CERT_NONE

    timeout = aiohttp.ClientTimeout(total=120, connect=20)
    connector = aiohttp.TCPConnector(ssl=ssl_ctx)

    last_err = "Unknown PDF error"
    try:
        async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
            for headers in header_profiles:
                async with session.get(url, headers=headers, allow_redirects=True) as resp:
                    if resp.status == 429:
                        raise RateLimitError("HTTP 429 Too Many Requests from PDF server")
                    if resp.status != 200:
                        last_err = f"HTTP {resp.status} from PDF server"
                        continue

                    content_type = resp.headers.get("Content-Type", "").lower()
                    if "text/html" in content_type:
                        body_snippet = (await resp.text(errors="ignore"))[:100].strip()
                        last_err = f"Server returned HTML instead of PDF ({body_snippet})"
                        continue

                    total_bytes = int(resp.headers.get("Content-Length", 0))
                    bytes_written = 0
                    last_update = time.time()
                    start_dl = last_update

                    with open(pdf_path, "wb") as f:
                        async for chunk in resp.content.iter_chunked(1048576):  # 1MB chunks
                            if chunk:
                                f.write(chunk)
                                bytes_written += len(chunk)
                                now = time.time()
                                if progress_cb and (now - last_update >= 6.0):
                                    last_update = now
                                    speed = bytes_written / max(now - start_dl, 1.0)
                                    if total_bytes > 0:
                                        pct = bytes_written / total_bytes * 100
                                        bar = _make_file_bar(pct)
                                        eta_s = max(0, int((total_bytes - bytes_written) / max(speed, 1.0)))
                                        await progress_cb(
                                            f"⬇️ <b>Downloading PDF:</b> [{bar}] <b>{pct:.1f}%</b>\n"
                                            f"📦 <code>{helper._format_bytes(bytes_written)} / {helper._format_bytes(total_bytes)}</code> • ⚡ <code>{helper._format_bytes(speed)}/s</code> • ⏳ <code>{eta_s}s</code>"
                                        )
                                    else:
                                        await progress_cb(
                                            f"⬇️ <b>Downloading PDF:</b> <code>{helper._format_bytes(bytes_written)}</code> • ⚡ <code>{helper._format_bytes(speed)}/s</code>"
                                        )

                    if bytes_written == 0:
                        last_err = "Downloaded 0 bytes (empty file)"
                        continue

                    return True, ""

        # Cloudflare TLS fingerprint fallback via cloudscraper when aiohttp gets 403/HTML
        if "403" in last_err or "HTML" in last_err:
            ok_cs, err_cs = await asyncio.to_thread(
                _download_pdf_cloudscraper_sync, url, pdf_path, header_profiles[:4]
            )
            if ok_cs:
                return True, ""
            if "429" in err_cs:
                raise RateLimitError(err_cs)
            last_err = err_cs or last_err

        return False, last_err
    except RateLimitError:
        raise
    except asyncio.TimeoutError:
        return False, "PDF download timed out (120s)"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


async def _refresh_pdf_url(url_data: dict) -> str:
    """Re-fetch a fresh signed PDF URL from AppX/ClassX endpoints when 403/expired occurs."""
    api_base = url_data.get("api_base", "")
    batch_id = url_data.get("batch_id", "")
    token = url_data.get("token", "")
    userid = url_data.get("userid", "")
    if not (api_base and batch_id):
        return url_data.get("url", "")
    if not (
        url_data.get("video_id")
        or (url_data.get("subject_id") and url_data.get("topic_id"))
        or url_data.get("parent_id")
    ):
        return url_data.get("url", "")

    headers = {
        "Client-Service": "Appx",
        "source": "website",
        "Auth-Key": "appxapi",
        "Authorization": token,
        "User-ID": str(userid),
        "User-Agent": "okhttp/4.9.1",
    }
    try:
        async with aiohttp.ClientSession() as session:
            refreshed, new_cookie = await resolve_single_pdf_url(
                session, api_base, batch_id, headers, url_data
            )
            if new_cookie:
                url_data["cookie"] = new_cookie
            return refreshed or url_data.get("url", "")
    except RateLimitError:
        raise
    except Exception as e:
        LOGGER.error(f"Fresh PDF URL refresh failed ({url_data.get('name')}): {e}")
        return url_data.get("url", "")


async def _refresh_video_url(url_data: dict) -> str:
    api_base = url_data.get("api_base", "")
    batch_id = url_data.get("batch_id", "")
    video_id = url_data.get("video_id", "")
    token = url_data.get("token", "")
    userid = url_data.get("userid", "")
    if not (api_base and batch_id and video_id):
        return url_data.get("url", "")

    headers = {
        "Client-Service": "Appx",
        "source": "website",
        "Auth-Key": "appxapi",
        "Authorization": token,
        "User-ID": str(userid),
        "User-Agent": "okhttp/4.9.1"
    }
    try:
        vid_meta: dict = {}
        async with aiohttp.ClientSession() as session:
            refreshed = await resolve_single_video_url(
                session,
                api_base,
                batch_id,
                video_id,
                headers,
                item_data=None,
                preferred_resolution=str(url_data.get("resolution") or "best"),
                extra_meta=vid_meta,
            )
            if vid_meta.get("cookie") and not url_data.get("cookie"):
                url_data["cookie"] = vid_meta["cookie"]
            if vid_meta.get("thumbnail") and not url_data.get("thumbnail"):
                url_data["thumbnail"] = vid_meta["thumbnail"]
            return refreshed
    except RateLimitError:
        raise
    except Exception as e:
        LOGGER.error(f"Fresh URL refresh failed for {video_id}: {e}")
        return url_data.get("url", "")


async def process_single_item(
    bot,
    course_id,
    course_name,
    url_data,
    save_dir,
    credit,
    thumb,
    chat_id,
    counters: dict,
    max_retries: int = DEFAULT_MAX_RETRIES,
    progress_cb=None,
    forum_id: int | None = None,
    force_reupload: bool = False,
    log_forum_id: int | None = None,
    use_log_cache: bool = True,
    scheduled: bool = False,
    scheduled_posted_keys: set[str] | None = None,
    batch_thumb: str | None = None,
):
    raw_name = url_data.get("name", "Untitled")
    name = await _maybe_await(helper.sanitize_name(raw_name))
    subjectname = url_data.get("subjectName", "General")
    topicname = url_data.get("topicName", "General")
    chapter_name = url_data.get("chapterName", "")
    timestamp = url_data.get("timestamp", "")
    file_type = url_data.get("type", "video")
    style_key = str(url_data.get("caption_style") or "1")
    resolution = str(url_data.get("resolution") or "best")

    if not log_forum_id:
        log_forum_id = await _get_or_create_log_batch_topic(bot, course_name, course_id)

    forum_title = _resolve_forum_topic_title(subjectname, topicname, chapter_name)
    is_forum_chat = await _chat_supports_topics(bot, chat_id)

    if is_forum_chat:
        if not forum_id or int(forum_id) <= 1:
            forum_id = await _get_or_create_forum_topic(bot, chat_id, forum_title)

        if not forum_id or int(forum_id) <= 1:
            LOGGER.error(f"[Strict Topic Routing] Could not resolve Forum Topic for '{forum_title}' — aborting General dump!")
            counters["failed"] += 1
            await _notify_failed_file(
                bot,
                course_id,
                name,
                reason=f"Could not create Forum Topic '{forum_title}'",
                url_preview=url_data.get("url", ""),
                log_forum_id=log_forum_id,
            )
            return False

        target_thread_id: int | None = int(forum_id)
        app_topic_thumb = str(url_data.get("topicThumbnail") or "").strip()
        if app_topic_thumb.lower() in {"", "no", "none", "null", "0"}:
            app_topic_thumb = ""
        _thumb_lower = str(thumb or "").strip().lower()
        if _thumb_lower in {"off", "__off__", "without"}:
            topic_thumb = None
        elif app_topic_thumb:
            topic_thumb = app_topic_thumb
        elif _thumb_lower not in {"", "no", "none", "null"}:
            topic_thumb = thumb
        else:
            topic_thumb = batch_thumb
    else:
        target_thread_id = None
        topic_thumb = None
    ts_str = await _maybe_await(helper.convert_timestamp(timestamp)) if timestamp else "N/A"
    display_topic = forum_title if forum_title and forum_title != "General" else topicname
    folder_path = _build_folder_path(subjectname, topicname, chapter_name, forum_title)
    seq_num = counters.get("processed", 0) or (counters.get("video", 0) + counters.get("pdf", 0) + 1)
    owner_uid = (
        url_data.get("user_id")
        or ACTIVE_BATCHES.get(str(course_id).strip(), {}).get("user_id")
        or getattr(Config, "ADMIN_ID", "")
    )
    user_handle = await _resolve_user_handle(bot, owner_uid)
    video_caption, pdf_caption, quiz_caption = _format_item_captions(
        style_key,
        raw_name,
        course_name,
        subjectname,
        display_topic,
        ts_str,
        credit,
        file_seq_id=seq_num,
        question_count=url_data.get("question_count", 0),
        raw_ts=timestamp,
        user_handle=user_handle,
        folder_path=folder_path,
    )

    fail_reason = "Unknown error"
    url_refreshed_once = False

    for attempt in range(1, max_retries + 2):
        if is_batch_stopped(course_id):
            return False

        url = url_data.get("url", "")
        primary_url = url.split("||")[0].strip() if url else ""

        is_bad, bad_reason = _is_broken_or_error_url(url)
        if is_bad:
            fail_reason = bad_reason
            if attempt <= max_retries:
                backoff_s = 3 * attempt
                if progress_cb:
                    await progress_cb(f"🔄 <b>Invalid URL, Auto-Retrying ({attempt}/{max_retries}) in {backoff_s}s...</b>")
                await asyncio.sleep(backoff_s)
                if file_type == "video" and not url_refreshed_once:
                    try:
                        url_data["url"] = await _refresh_video_url(url_data)
                        url_refreshed_once = True
                    except RateLimitError:
                        fail_reason = "Rate Limit (429) during URL refresh"
                        break
                continue
            counters["failed"] += 1
            await _notify_failed_file(
                bot,
                course_id,
                name,
                reason=fail_reason,
                url_preview=str(url),
                silent_on_reupload=force_reupload,
                log_forum_id=log_forum_id,
            )
            return False

        if not force_reupload and await db_instance.is_file_uploaded(course_id, primary_url):
            return True

        if target_thread_id and not scheduled:
            await _ensure_topic_thumbnail(
                bot, chat_id, target_thread_id, topic_thumb, course_name, course_id
            )

        await _ensure_topic_header_text(
            bot,
            chat_id,
            course_name,
            forum_title,
            subject_name=subjectname,
            forum_id=target_thread_id,
            course_id=course_id,
            scheduled=scheduled,
            scheduled_posted_keys=scheduled_posted_keys,
        )

        success = False
        if use_log_cache or url_data.get("_force_log_forward"):
            success = await logdb.check_and_send_from_db(
                bot,
                primary_url,
                int(chat_id),
                video_caption,
                pdf_caption,
                counters["pdf"],
                counters["video"],
                target_thread_id,
                is_pdf=(file_type in ("pdf", "quiz_html")),
            )
        if success:
            copied_mid = getattr(success, "id", None)
            if copied_mid:
                url_data["_uploaded_msg_id"] = int(copied_mid)
            await db_instance.mark_file_uploaded(
                course_id, primary_url, chat_id, forum_id=target_thread_id, group_msg_id=copied_mid
            )
            if file_type in ("pdf", "quiz_html"):
                counters["pdf"] += 1
            else:
                counters["video"] += 1
            await asyncio.sleep(0.8)
            return True

        # 1. VIDEO UPLOAD
        if file_type == "video":
            yt_video_id = await _maybe_await(helper.get_youtube_video_id(primary_url))
            if yt_video_id:
                if is_batch_stopped(course_id):
                    return False
                from constant.buttom import yt_keyboard
                kb = yt_keyboard(
                    f"https://www.youtube.com/watch?v={yt_video_id}",
                    f"https://www.youtube.com/watch?v={yt_video_id}"
                )
                yt_kwargs = dict(
                    chat_id=int(chat_id),
                    text=msg.YT_VIDEO_CAPTION + f"\n\n📖 <b>Subject:</b> {html.escape(subjectname)}\n📂 <b>Topic:</b> {html.escape(display_topic)}\n📁 <b>Folder:</b> {html.escape(folder_path)}\n📌 <b>{html.escape(name)}</b>",
                    reply_markup=kb,
                )
                if target_thread_id and int(target_thread_id) > 1:
                    yt_kwargs["message_thread_id"] = int(target_thread_id)
                sent_msg = await bot.send_message(**yt_kwargs)
                url_data["_uploaded_msg_id"] = int(sent_msg.id)
                await db_instance.save_msg_id(primary_url, sent_msg.id, course_id=course_id)
                await db_instance.mark_file_uploaded(
                    course_id, primary_url, chat_id, forum_id=target_thread_id, group_msg_id=sent_msg.id
                )
                counters["video"] += 1
                await asyncio.sleep(1.0)
                return True

            if progress_cb:
                retry_tag = f" (Retry {attempt - 1}/{max_retries})" if attempt > 1 else ""
                await progress_cb(f"⬇️ <b>Downloading Video{retry_tag}:</b> [{_make_file_bar(0)}] <b>0.0%</b>")

            try:
                filename = await helper.download_video(
                    url,
                    name,
                    save_dir,
                    credit,
                    progress_cb=progress_cb,
                    resolution=resolution,
                    api_base=url_data.get("api_base", ""),
                    cookie=url_data.get("cookie", ""),
                )
                if is_batch_stopped(course_id):
                    return False
                if filename and os.path.exists(filename) and os.path.getsize(filename) > 0:
                    if progress_cb:
                        await progress_cb(
                            f"⬆️ <b>Uploading Video:</b> [{_make_file_bar(0)}] <b>0.0%</b>\n"
                            f"📦 <code>{helper._format_bytes(os.path.getsize(filename))}</code> • 🚀 Starting upload..."
                        )
                    _thumb_lower = str(thumb or "").strip().lower()
                    if _thumb_lower in {"off", "__off__", "without"}:
                        effective_video_thumb = "__OFF__"
                    elif _thumb_lower not in {"", "no", "none", "null"}:
                        effective_video_thumb = thumb
                    else:
                        effective_video_thumb = url_data.get("thumbnail") or None
                    sent_msg = await helper.send_vid(
                        bot,
                        primary_url,
                        video_caption,
                        filename,
                        name,
                        int(chat_id),
                        target_thread_id,
                        effective_video_thumb,
                        progress_cb=progress_cb,
                        log_forum_id=log_forum_id,
                        course_id=course_id,
                    )
                    if sent_msg:
                        url_data["_uploaded_msg_id"] = int(sent_msg.id)
                        await db_instance.mark_file_uploaded(
                            course_id, primary_url, chat_id, forum_id=target_thread_id, group_msg_id=sent_msg.id
                        )
                        counters["video"] += 1
                        return True
                    fail_reason = "Telegram video upload returned None"
                else:
                    fail_reason = "download_video returned empty or missing file"
            except Exception as ve:
                fail_reason = f"{type(ve).__name__}: {ve}"
                if "429" in fail_reason or "Too Many Requests" in fail_reason:
                    break

            if attempt <= max_retries and not is_batch_stopped(course_id):
                backoff_s = 3 * attempt
                if progress_cb:
                    await progress_cb(f"🔄 <b>Auto-Retrying Video ({attempt}/{max_retries}) in {backoff_s}s...</b>")
                await asyncio.sleep(backoff_s)
                if not url_refreshed_once:
                    try:
                        url_data["url"] = await _refresh_video_url(url_data)
                        url_refreshed_once = True
                    except RateLimitError:
                        fail_reason = "Rate Limit (429) during URL refresh"
                        break
                continue

        # 2. PDF UPLOAD
        elif file_type == "pdf":
            pdf_path = os.path.join(save_dir, f"{name}.pdf")
            if not url_refreshed_once and _is_signed_url_expired(primary_url):
                try:
                    fresh_pdf = await _refresh_pdf_url(url_data)
                    if fresh_pdf:
                        url_data["url"] = fresh_pdf
                        primary_url = fresh_pdf.split("||")[0].strip()
                    url_refreshed_once = True
                except RateLimitError:
                    fail_reason = "Rate Limit (429) during PDF URL refresh"
                    break
            if progress_cb:
                retry_tag = f" (Retry {attempt - 1}/{max_retries})" if attempt > 1 else ""
                await progress_cb(f"⬇️ <b>Downloading PDF{retry_tag}:</b> [{_make_file_bar(0)}] <b>0.0%</b>")
            try:
                ok, err_msg = await _download_pdf_with_headers(primary_url, pdf_path, url_data, progress_cb=progress_cb)
                if is_batch_stopped(course_id):
                    return False
                if ok and os.path.exists(pdf_path) and os.path.getsize(pdf_path) > 0:
                    last_pdf_up = [0.0]

                    async def _pdf_up_progress(cur, tot):
                        now = time.time()
                        if progress_cb and (now - last_pdf_up[0] >= 6.0 or cur == tot):
                            last_pdf_up[0] = now
                            pct = (cur / tot * 100) if tot else 0
                            bar = _make_file_bar(pct)
                            await progress_cb(
                                f"⬆️ <b>Uploading PDF:</b> [{bar}] <b>{pct:.1f}%</b>\n"
                                f"📦 <code>{helper._format_bytes(cur)} / {helper._format_bytes(tot)}</code>"
                            )

                    pdf_send_kwargs = dict(
                        chat_id=int(chat_id),
                        document=pdf_path,
                        caption=pdf_caption,
                        file_name=f"{name}.pdf",
                        progress=_pdf_up_progress,
                    )
                    if target_thread_id and int(target_thread_id) > 1:
                        pdf_send_kwargs["message_thread_id"] = int(target_thread_id)
                    prog = await bot.send_document(**pdf_send_kwargs)
                    await _copy_to_log_group(bot, prog, primary_url, log_forum_id, course_id=course_id)

                    url_data["_uploaded_msg_id"] = int(prog.id)
                    await db_instance.mark_file_uploaded(
                        course_id, primary_url, chat_id, forum_id=target_thread_id, group_msg_id=prog.id
                    )
                    counters["pdf"] += 1
                    await asyncio.sleep(0.8)
                    return True
                else:
                    fail_reason = err_msg or "PDF link invalid or empty file"
            except RateLimitError:
                fail_reason = "Rate Limit (429) from PDF server"
                break
            except Exception as e:
                fail_reason = f"{type(e).__name__}: {e}"
                LOGGER.error(f"PDF upload error ({name}): {e}")
            finally:
                try:
                    if os.path.exists(pdf_path):
                        os.remove(pdf_path)
                except Exception:
                    pass

            if attempt <= max_retries and not is_batch_stopped(course_id):
                backoff_s = 3 * attempt
                if progress_cb:
                    await progress_cb(f"🔄 <b>Auto-Retrying PDF ({attempt}/{max_retries}) in {backoff_s}s...</b>")
                await asyncio.sleep(backoff_s)
                if not url_refreshed_once:
                    try:
                        url_data["url"] = await _refresh_pdf_url(url_data)
                        url_refreshed_once = True
                    except RateLimitError:
                        fail_reason = "Rate Limit (429) during PDF URL refresh"
                        break
                continue

        # 3. QUIZ HTML UPLOAD
        elif file_type == "quiz_html":
            os.makedirs(save_dir, exist_ok=True)
            html_path = os.path.join(save_dir, f"{name}.html")
            html_body = url_data.get("html_content", "")
            if not html_body:
                fail_reason = "Quiz HTML content was empty"
                break

            try:
                with open(html_path, "w", encoding="utf-8") as hf:
                    hf.write(html_body)

                if progress_cb:
                    await progress_cb(f"⬆️ <b>Uploading Quiz (.html):</b> [{_make_file_bar(100)}] <b>100%</b>")

                quiz_send_kwargs = dict(
                    chat_id=int(chat_id),
                    document=html_path,
                    caption=quiz_caption,
                    file_name=f"{name}.html",
                )
                if target_thread_id and int(target_thread_id) > 1:
                    quiz_send_kwargs["message_thread_id"] = int(target_thread_id)
                prog = await bot.send_document(**quiz_send_kwargs)
                await _copy_to_log_group(bot, prog, primary_url, log_forum_id, course_id=course_id)

                url_data["_uploaded_msg_id"] = int(prog.id)
                await db_instance.mark_file_uploaded(
                    course_id, primary_url, chat_id, forum_id=target_thread_id, group_msg_id=prog.id
                )
                counters["pdf"] += 1
                await asyncio.sleep(0.8)
                return True
            except Exception as qe:
                fail_reason = f"{type(qe).__name__}: {qe}"
                LOGGER.error(f"Quiz HTML upload error ({name}): {qe}")
            finally:
                try:
                    if os.path.exists(html_path):
                        os.remove(html_path)
                except Exception:
                    pass

            if attempt <= max_retries and not is_batch_stopped(course_id):
                await asyncio.sleep(3 * attempt)
                continue
            break

    if not is_batch_stopped(course_id):
        counters["failed"] += 1
        await _notify_failed_file(
            bot,
            course_id,
            name,
            reason=fail_reason,
            url_preview=url_data.get("url", ""),
            silent_on_reupload=force_reupload,
            log_forum_id=log_forum_id,
        )
    return False


async def start_live_stream_batch(
    bot,
    course_id,
    api_base,
    token,
    userid,
    status_msg=None,
    force_reupload: bool = False,
    use_log_cache: bool = True,
    scheduled: bool = False,
):
    """
    Main Sequential Live Stream Entrypoint:
    - Processes 1 item at a time in exact app order (Rate-limit safe).
    - Single video uses 16-thread downloader + multi-connection MTProto upload for 20 MB/s+ speed.
    """
    global GLOBAL_STOP
    GLOBAL_STOP = False

    cursor = db_instance.batches.find({"course_id": course_id})
    batches = await cursor.to_list(length=1)
    if not batches:
        cursor = db_instance.batches.find({"course_id": str(course_id)})
        batches = await cursor.to_list(length=1)
    data = batches[0] if batches else {}

    if not data:
        LOGGER.error(f"Batch not found for course_id: {course_id}")
        return

    course_name = data.get("select", "Unknown")
    save_dir = os.path.join("downloads", str(course_id))
    credit = data.get("credit", "")
    thumb = data.get("thumb", None)
    batch_thumb = data.get("batch_thumb", None)
    chat_id = data.get("group_id", "")
    user_id = data.get("user_id", "")
    resolution = str(data.get("resolution") or "best")
    selected_subjects = data.get("selected_subjects") or None
    log_forum_id = await _get_or_create_log_batch_topic(bot, course_name, course_id)
    start_time = time.time()

    if not batch_thumb and api_base and token:
        batch_thumb = await fetch_batch_thumbnail(api_base, course_id, token, userid=str(userid or ""))
        if batch_thumb:
            await db_instance.update_batch_thumb(course_id, batch_thumb)

    _thumb_lower = str(thumb or "").strip().lower()
    _has_custom_thumb = _thumb_lower not in {"", "no", "none", "null", "off", "__off__", "without"}
    report_thumb = batch_thumb or (thumb if _has_custom_thumb else None)
    if _thumb_lower in {"off", "__off__", "without"}:
        topic_thumb = None
    elif _has_custom_thumb:
        topic_thumb = thumb
    else:
        topic_thumb = batch_thumb
    report_media_state: dict = {}
    if status_msg and getattr(status_msg, "photo", None):
        report_media_state["photo_file_id"] = status_msg.photo.file_id

    ephemeral_msgs: list = []
    if status_msg:
        ephemeral_msgs.append(status_msg)

    mode_icon = "♻️" if force_reupload else "⚡"
    mode_label = "FULL RE-UPLOAD / RECOVERY" if force_reupload else "LIVE STREAM"
    if not status_msg and chat_id:
        try:
            status_msg = await send_progress_card(
                bot,
                int(chat_id),
                f"{mode_icon} <b>{DEV_BRAND} — {mode_label}</b>\n\n"
                f"📚 <b>Batch:</b> {html.escape(str(course_name))} (<code>{course_id}</code>)\n"
                f"🔍 <b>Status:</b> Scanning lectures & uploading live...\n\n"
                f"🛠 <i>Developer: <b>{DEV_BRAND}</b></i>",
                photo=report_thumb,
                media_state=report_media_state,
                cache_dir=save_dir,
            )
            ephemeral_msgs.append(status_msg)
        except Exception as e:
            LOGGER.error(f"Could not send group status message: {e}")

    queue = asyncio.Queue(maxsize=2)
    stats = {"scanned": 0, "scan_done": False, "rate_limited": None, "stopped": False}
    counters = {"video": 0, "pdf": 0, "failed": 0, "processed": 0}
    live_state = {
        "subject": "🔍 Scanning...",
        "topic": "⚙️ Initializing...",
        "title": "⏳ Initializing...",
        "action": "⏳ Waiting for queue...",
        "active_topic_id": None,
        "topic_status_msg": None,
    }
    last_render_ts = [0.0]

    batch_key = str(course_id).strip()
    STOP_FLAGS[batch_key] = False
    scheduled_posted_keys: set[str] = set()
    scheduled_added_items: list[dict] = []
    if chat_id and str(chat_id).lstrip("-").isdigit():
        CHANNEL_LAST_TOPIC.pop(f"{int(chat_id)}:{course_id}", None)
    ACTIVE_BATCHES[batch_key] = {
        "name": course_name,
        "chat_id": chat_id,
        "user_id": user_id,
    }

    def _build_progress_text() -> str:
        total_scanned = max(stats["scanned"], counters["processed"])
        overall_pct = (counters["processed"] / total_scanned * 100) if total_scanned > 0 else 0.0
        overall_bar = _make_overall_bar(overall_pct)
        elapsed_str = _format_duration(time.time() - start_time)
        scan_state = "✅ Completed" if stats["scan_done"] else f"🔍 Scanning ({stats['scanned']})"
        header_icon = "♻️" if force_reupload else "⚡"
        header_label = "FULL RECOVERY" if force_reupload else "LIVE STREAM"

        return (
            f"{header_icon} <b>{DEV_BRAND} — {header_label}</b>\n\n"
            f"📚 <b>Batch:</b> {html.escape(str(course_name))} (<code>{course_id}</code>)\n"
            f"📊 <b>Overall:</b> [{overall_bar}] <b>{overall_pct:.1f}%</b> (<code>{counters['processed']}/{total_scanned}</code>)\n"
            f"⏱️ <b>Elapsed:</b> <code>{elapsed_str}</code> • 📡 <b>Scanner:</b> {scan_state}\n\n"
            f"<blockquote>"
            f"📖 <b>Subject:</b> {html.escape(str(live_state['subject']))}\n"
            f"📂 <b>Topic:</b> {html.escape(str(live_state['topic']))}\n"
            f"📌 <b>File:</b> <code>{html.escape(str(live_state['title']))}</code>\n"
            f"{live_state['action']}"
            f"</blockquote>\n\n"
            f"🎥 <b>Videos:</b> <code>{counters['video']}</code> | "
            f"📄 <b>PDFs/Quizzes:</b> <code>{counters['pdf']}</code> | "
            f"❌ <b>Skipped:</b> <code>{counters['failed']}</code>\n"
            f"🛠️ <i>Developer: <b>{DEV_BRAND}</b></i>"
        )

    async def render_status_card(force: bool = False):
        if stats.get("rate_limited") or is_batch_stopped(batch_key):
            return
        now = time.time()
        if not force and (now - last_render_ts[0] < 6.0):
            return
        last_render_ts[0] = now
        card_text = _build_progress_text()

        if status_msg:
            try:
                await edit_progress_card(status_msg, card_text)
            except Exception:
                pass

        t_msg = live_state.get("topic_status_msg")
        if t_msg:
            try:
                await edit_progress_card(t_msg, card_text)
            except Exception:
                pass

    async def update_live_action(action_html: str):
        live_state["action"] = action_html
        await render_status_card(force=False)

    async def producer():
        try:
            await stream_batch_apnaex_logic(
                course_id,
                api_base,
                token,
                userid,
                queue,
                stats,
                stop_check=lambda: is_batch_stopped(batch_key),
                selected_subjects=selected_subjects,
                resolution=resolution,
            )
        except RateLimitError as rle:
            err_card = (
                f"🛑 <b>RATE LIMIT (429) DETECTED — STOPPED SAFELY</b>\n\n"
                f"📚 <b>Batch:</b> {html.escape(str(course_name))} (<code>{course_id}</code>)\n"
                f"⚠️ <b>Reason:</b> {html.escape(str(rle))}\n"
                f"✅ <b>Saved Progress:</b> {counters['video']} Videos, {counters['pdf']} PDFs/Quizzes uploaded.\n"
                f"💡 <b>Resume after 1 hr:</b> App select karke <b>▶️ Resume</b> par click karein.\n\n"
                f"🛠 <i>Developer: <b>{DEV_BRAND}</b></i>"
            )
            for target_msg in (status_msg, live_state.get("topic_status_msg")):
                if target_msg:
                    try:
                        await edit_progress_card(target_msg, err_card)
                    except Exception:
                        pass
        except Exception as e:
            LOGGER.error(f"Producer stream error: {e}")

    async def _repost_bottom_card(old_msg, text: str, thread_id: int | None = None):
        if old_msg:
            await _safe_delete_message(old_msg)
            if old_msg in ephemeral_msgs:
                ephemeral_msgs.remove(old_msg)
        new_msg = await send_progress_card(
            bot,
            int(chat_id),
            text,
            photo=report_thumb,
            thread_id=thread_id,
            media_state=report_media_state,
            cache_dir=save_dir,
        )
        ephemeral_msgs.append(new_msg)
        last_render_ts[0] = time.time()
        return new_msg

    async def consumer():
        nonlocal status_msg
        topic_last_kept_msg_id: dict[int, int] = {}
        reordered_url_keys: set[str] = set()
        while True:
            item = await queue.get()
            if item is None or is_batch_stopped(batch_key):
                if is_batch_stopped(batch_key):
                    stats["stopped"] = True
                queue.task_done()
                break

            latest_doc = await db_instance.batches.find_one({"course_id": course_id}) or data
            item["caption_style"] = str(latest_doc.get("caption_style") or "1")
            item["resolution"] = str(latest_doc.get("resolution") or resolution or "best")

            subj = item.get("subjectName", "General")
            topc = item.get("topicName", "General")
            chap = item.get("chapterName", "")
            forum_title = _resolve_forum_topic_title(subj, topc, chap)
            is_forum_chat = await _chat_supports_topics(bot, chat_id)
            forum_id = await _get_or_create_forum_topic(bot, chat_id, forum_title) if is_forum_chat else None

            clean_url_key = str(item.get("url", "")).split("||")[0].split("?")[0].strip()
            existing_up = None
            is_reordered_item = bool(clean_url_key and clean_url_key in reordered_url_keys)
            if is_reordered_item:
                item["_force_log_forward"] = True
                reordered_url_keys.discard(clean_url_key)
            elif not force_reupload and clean_url_key:
                existing_up = await db_instance.get_uploaded_file(course_id, clean_url_key)

            already_done = bool(not force_reupload and not is_reordered_item and existing_up)

            if forum_id and not already_done and forum_id != live_state.get("active_topic_id"):
                old_t_msg = live_state.get("topic_status_msg")
                live_state["active_topic_id"] = forum_id
                live_state["topic_status_msg"] = None
                try:
                    live_state["topic_status_msg"] = await _repost_bottom_card(
                        old_t_msg, _build_progress_text(), thread_id=int(forum_id)
                    )
                except Exception as te:
                    LOGGER.warning(f"Could not post progress msg in topic {forum_id}: {te}")

            counters["processed"] += 1
            live_state["subject"] = subj
            live_state["topic"] = topc
            live_state["title"] = item.get("name", "Untitled")[:50]
            live_state["action"] = (
                "⏭️ Already uploaded, checking next..."
                if already_done
                else "🔍 Checking cache / preparing..."
            )
            await render_status_card(force=not already_done)

            prev_uploaded_total = counters["video"] + counters["pdf"]
            topic_scope_id = int(forum_id) if (forum_id and int(forum_id) > 1) else 0
            if existing_up:
                ex_gmid = int(existing_up.get("group_msg_id") or 0)
                ex_fid = int(existing_up.get("forum_id") or 0)
                if ex_gmid > 0 and ex_fid == topic_scope_id:
                    topic_last_kept_msg_id[topic_scope_id] = max(
                        topic_last_kept_msg_id.get(topic_scope_id, 0), ex_gmid
                    )

            try:
                await process_single_item(
                    bot=bot,
                    course_id=course_id,
                    course_name=course_name,
                    url_data=item,
                    save_dir=save_dir,
                    credit=credit,
                    thumb=thumb,
                    chat_id=chat_id,
                    counters=counters,
                    max_retries=DEFAULT_MAX_RETRIES,
                    progress_cb=update_live_action,
                    forum_id=forum_id,
                    force_reupload=force_reupload,
                    log_forum_id=log_forum_id,
                    use_log_cache=use_log_cache,
                    scheduled=scheduled,
                    scheduled_posted_keys=scheduled_posted_keys,
                    batch_thumb=batch_thumb,
                )
            except Exception as e:
                LOGGER.error(f"Consumer item error: {e}")
            finally:
                queue.task_done()

            if is_batch_stopped(batch_key):
                stats["stopped"] = True
                break

            uploaded_now = (counters["video"] + counters["pdf"]) > prev_uploaded_total
            if uploaded_now and not stats.get("rate_limited") and not is_batch_stopped(batch_key):
                if scheduled and not is_reordered_item:
                    scheduled_added_items.append(
                        {
                            "name": item.get("name", "Untitled"),
                            "type": item.get("type", "video"),
                            "topic": forum_title or topc,
                        }
                    )
                new_mid = int(item.get("_uploaded_msg_id") or 0)
                has_log_group = bool(
                    getattr(Config, "LOG_GROUP_ID", None) or getattr(Config, "LOG_CHANNEL", None)
                )
                if not force_reupload and new_mid > 0 and has_log_group:
                    after_mid = topic_last_kept_msg_id.get(topic_scope_id, 0)
                    later_docs = await db_instance.get_topic_files_after_msg(
                        course_id, chat_id, topic_scope_id, after_msg_id=after_mid, before_msg_id=new_mid
                    )
                    if later_docs:
                        del_msg_ids = [
                            int(d["group_msg_id"])
                            for d in later_docs
                            if str(d.get("group_msg_id", "")).isdigit()
                        ]
                        for idx in range(0, len(del_msg_ids), 100):
                            chunk = del_msg_ids[idx : idx + 100]
                            try:
                                await bot.delete_messages(int(chat_id), chunk)
                            except Exception as de:
                                LOGGER.warning(
                                    f"Could not delete out-of-order messages in topic {topic_scope_id}: {de}"
                                )
                        await db_instance.unmark_uploaded_files_by_ids(
                            [d["_id"] for d in later_docs if "_id" in d]
                        )
                        for d in later_docs:
                            if d.get("url_key"):
                                reordered_url_keys.add(d["url_key"])
                        LOGGER.info(
                            f"[Topic Sequence Reorder] Batch={course_id} | Topic={topic_scope_id} | "
                            f"Deleted & queued {len(later_docs)} item(s) for log-forward after msg {new_mid}"
                        )
                if new_mid > 0:
                    topic_last_kept_msg_id[topic_scope_id] = max(
                        topic_last_kept_msg_id.get(topic_scope_id, 0), new_mid
                    )

                live_state["action"] = "✅ Uploaded! Moving to next item..."
                bottom_text = _build_progress_text()
                if forum_id:
                    old_t_msg = live_state.get("topic_status_msg")
                    live_state["topic_status_msg"] = None
                    try:
                        live_state["topic_status_msg"] = await _repost_bottom_card(
                            old_t_msg, bottom_text, thread_id=int(forum_id)
                        )
                    except Exception as te:
                        LOGGER.warning(f"Could not move progress card to bottom in topic {forum_id}: {te}")
                elif status_msg and chat_id:
                    old_s_msg = status_msg
                    status_msg = None
                    try:
                        status_msg = await _repost_bottom_card(old_s_msg, bottom_text)
                    except Exception as se:
                        LOGGER.warning(f"Could not move progress card to bottom in chat {chat_id}: {se}")

            await db_instance.save_batch_status(
                user_id,
                course_id,
                f"Live: {counters['processed']}/{stats['scanned']} | PDFs: {counters['pdf']} | Videos: {counters['video']}"
            )

    try:
        await asyncio.gather(producer(), consumer())
    finally:
        STOP_FLAGS.pop(batch_key, None)
        ACTIVE_BATCHES.pop(batch_key, None)

    if not stats["rate_limited"]:
        await _safe_delete_message(live_state.get("topic_status_msg"))
        await _cleanup_message_list(ephemeral_msgs)

    if stats.get("stopped"):
        await db_instance.save_batch_status(user_id, course_id, "stopped")
        try:
            stop_notice = await bot.send_message(
                int(chat_id),
                f"🛑 <b>Batch Stopped Manually!</b>\n\n"
                f"📚 <b>Batch:</b> {html.escape(str(course_name))} (<code>{course_id}</code>)\n"
                f"🎥 <b>Videos:</b> {counters['video']} | 📄 <b>PDFs/Quizzes:</b> {counters['pdf']} | ❌ <b>Skipped:</b> {counters['failed']}\n"
                f"💡 <b>Resume anytime:</b> App select karke <b>▶️ Resume</b> par click karein.\n\n"
                f"🛠 <i>Developer: <b>{DEV_BRAND}</b></i>"
            )
            asyncio.create_task(_delayed_delete(stop_notice, 30))
        except Exception:
            pass
    elif not stats["rate_limited"]:
        final_status = "partial_failed" if (counters["failed"] > 0 and not force_reupload) else "completed"
        await db_instance.save_batch_status(user_id, course_id, final_status)
        if not scheduled:
            try:
                summary_msg = msg.LAST_BATCH_COMPLETED.format(course_id, course_name, counters["pdf"], counters["video"])
                if counters["failed"] > 0 and not force_reupload:
                    summary_msg += f"\n\n⚠️ <b>Skipped Files (After Auto-Retry):</b> {counters['failed']}"
                summary_msg += f"\n\n🛠 <i>Developer: <b>{DEV_BRAND}</b></i>"
                await send_progress_card(
                    bot,
                    int(chat_id),
                    summary_msg,
                    photo=report_thumb,
                    media_state=report_media_state,
                    cache_dir=save_dir,
                )
            except Exception:
                pass
        elif chat_id:
            if scheduled_added_items:
                try:
                    await bot.send_message(
                        int(chat_id),
                        _format_scheduled_classes_summary_banner(
                            scheduled_added_items, failed_count=counters["failed"]
                        ),
                    )
                except Exception as sum_err:
                    LOGGER.warning(f"Could not post scheduled summary banner: {sum_err}")
            elif counters["failed"] > 0:
                try:
                    await bot.send_message(
                        int(chat_id),
                        f"⚠️ <b>Scheduled Auto-Update Finished with Skipped Files</b>\n\n"
                        f"📚 <b>Batch:</b> {html.escape(str(course_name))} (<code>{course_id}</code>)\n"
                        f"🎥 <b>New Videos:</b> {counters['video']} | 📄 <b>New PDFs:</b> {counters['pdf']} | ❌ <b>Failed:</b> {counters['failed']}",
                    )
                except Exception:
                    pass
            elif counters["video"] == 0 and counters["pdf"] == 0:
                try:
                    await bot.send_message(int(chat_id), _format_no_classes_today_banner())
                except Exception as nb_err:
                    LOGGER.warning(f"Could not post No Classes Today banner: {nb_err}")

    try:
        if os.path.exists(save_dir):
            shutil.rmtree(save_dir)
    except Exception:
        pass

    return {
        "rate_limited": stats.get("rate_limited"),
        "stopped": bool(stats.get("stopped")),
        "video": counters["video"],
        "pdf": counters["pdf"],
        "failed": counters["failed"],
    }


async def _delayed_delete(message_obj, delay_sec: int = 30):
    await asyncio.sleep(delay_sec)
    await _safe_delete_message(message_obj)


async def process_batch_upload(bot, course_id, all_data, status_msg=None):
    global GLOBAL_STOP
    GLOBAL_STOP = False

    cursor = db_instance.batches.find({"course_id": course_id})
    batches = await cursor.to_list(length=1)
    if not batches:
        cursor = db_instance.batches.find({"course_id": str(course_id)})
        batches = await cursor.to_list(length=1)
    data = batches[0] if batches else {}
    if not data:
        return

    course_name = data.get("select", "Unknown")
    save_dir = os.path.join("downloads", str(course_id))
    credit = data.get("credit", "")
    thumb = data.get("thumb", None)
    batch_thumb = data.get("batch_thumb", None)
    chat_id = data.get("group_id", "")
    counters = {"video": 0, "pdf": 0, "failed": 0, "processed": 0}

    batch_key = str(course_id).strip()
    STOP_FLAGS[batch_key] = False
    scheduled_posted_keys: set[str] = set()
    scheduled_added_items: list[dict] = []
    if chat_id and str(chat_id).lstrip("-").isdigit():
        CHANNEL_LAST_TOPIC.pop(f"{int(chat_id)}:{course_id}", None)
    ACTIVE_BATCHES[batch_key] = {
        "name": course_name,
        "chat_id": chat_id,
        "user_id": data.get("user_id", ""),
    }

    try:
        for item in all_data:
            if is_batch_stopped(batch_key):
                break
            counters["processed"] += 1
            item["caption_style"] = "1"
            await process_single_item(
                bot,
                course_id,
                course_name,
                item,
                save_dir,
                credit,
                thumb,
                chat_id,
                counters,
                max_retries=DEFAULT_MAX_RETRIES,
                batch_thumb=batch_thumb,
            )
    finally:
        STOP_FLAGS.pop(batch_key, None)
        ACTIVE_BATCHES.pop(batch_key, None)
